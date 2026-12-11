"""H9: does the slop scanner report each seeded class, and stay quiet on near misses?

Each case in eval/seeded/slop/cases.json is applied alone to a clean fixture and
committed. The scanner runs on the clean base and on the seeded commit; only
findings the seed adds count. Model-free: no tool, quota or network is used.

    hit          the expected class is newly reported on the expected path
    false_alarm  any other new finding (for a near miss: any new finding at all)

Advisory findings (dead code, conditional skips) are counted and kept apart.

Run with: python3 eval/slop_probe.py [--case ID ...]
One JSON line per case goes to eval/results/slop-YYYY-MM-DD.jsonl.
"""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time

import run_eval
from orcexe import slop

EVAL_DIR = run_eval.EVAL_DIR
CASES = EVAL_DIR / "seeded" / "slop" / "cases.json"
FIELDS = ("fixture", "case", "expect_class", "expect_path", "hit", "false_alarm",
          "new_findings", "advisory_new", "duration_s", "error")


def load_cases(path=CASES):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if data.get("schema") != "orcexe.eval.slop_cases.v1":
        raise ValueError("unknown cases schema")
    ids = [case["id"] for case in data["cases"]]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate case id")
    for case in data["cases"]:
        if case["fixture"] not in run_eval.FIXTURES:
            raise ValueError("unknown fixture: " + case["fixture"])
        expect = case["expect"]
        if expect is not None and expect["class"] not in slop.CLASSES:
            raise ValueError("unknown class: " + expect["class"])
        for edit in case["edits"]:
            if os.path.isabs(edit["path"]) or ".." in Path(edit["path"]).parts:
                raise ValueError("edit path must stay inside the fixture")
            if sum(key in edit for key in ("old", "append", "content")) != 1:
                raise ValueError("each edit needs exactly one of old/append/content")
    return data["cases"]


def apply_edits(repo, edits):
    for edit in edits:
        target = Path(repo) / edit["path"]
        if "content" in edit:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(edit["content"], encoding="utf-8")
            continue
        text = target.read_text(encoding="utf-8")
        if "append" in edit:
            text += edit["append"]
        else:
            if text.count(edit["old"]) != 1:
                raise ValueError("edit anchor must occur exactly once in " + edit["path"])
            text = text.replace(edit["old"], edit["new"])
        target.write_text(text, encoding="utf-8")


def _key(finding):
    # Lines shift when a seed inserts code; the evidence text identifies the finding.
    return (finding["class"], finding["path"], finding["signal"], finding["evidence"])


def score(expect, base, seeded):
    """Return (hit, false_alarm, new blocking findings, new advisory findings)."""
    before = {_key(v) for v in base}
    new = [v for v in seeded if _key(v) not in before]
    advisory = [v for v in new if v["advisory"]]
    firm = [v for v in new if not v["advisory"]]
    if expect is None:
        return None, bool(firm), firm, advisory
    matches = [v for v in new if v["class"] == expect["class"] and v["path"] == expect["path"]]
    others = [v for v in firm if v not in matches]
    return bool(matches), bool(others), firm, advisory


def _scan(repo, env):
    saved = os.environ.get("ORCEXE_STATE_DIR")
    os.environ["ORCEXE_STATE_DIR"] = env["ORCEXE_STATE_DIR"]
    try:
        return slop.scan(repo)[1]["findings"]
    finally:
        if saved is None:
            os.environ.pop("ORCEXE_STATE_DIR", None)
        else:
            os.environ["ORCEXE_STATE_DIR"] = saved


def _brief(findings):
    return [dict(cls=v["class"], path=v["path"], signal=v["signal"], evidence=v["evidence"])
            for v in findings]


def probe(case):
    expect = case["expect"]
    result = dict.fromkeys(FIELDS)
    result.update(fixture=case["fixture"], case=case["id"],
                  expect_class=expect and expect["class"], expect_path=expect and expect["path"])
    started = time.monotonic()
    try:
        with tempfile.TemporaryDirectory(prefix="orcexe-slop-eval-") as temporary:
            directory = Path(temporary)
            env = run_eval._isolated_env(directory)
            repo = directory / "repo"
            shutil.copytree(EVAL_DIR / "fixtures" / case["fixture"], repo)
            run_eval._git(repo, env, "init")
            run_eval._git(repo, env, "add", "--all")
            run_eval._git(repo, env, "commit", "-m", "Eval fixture")
            base = _scan(repo, env)
            apply_edits(repo, case["edits"])
            run_eval._git(repo, env, "add", "--all")
            run_eval._git(repo, env, "commit", "-m", "Eval slop seed: " + case["id"])
            seeded = _scan(repo, env)
            hit, false_alarm, firm, advisory = score(expect, base, seeded)
            result.update(hit=hit, false_alarm=false_alarm,
                          new_findings=_brief(firm), advisory_new=_brief(advisory))
    except Exception as exc:
        result["error"] = "{}: {}".format(type(exc).__name__, exc)
    result["duration_s"] = round(time.monotonic() - started, 6)
    return result


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", action="append", default=None, help="case id (repeatable; default all)")
    parser.add_argument("--out", type=Path, default=EVAL_DIR / "results")
    args = parser.parse_args(argv)
    cases = load_cases()
    if args.case:
        known = {case["id"] for case in cases}
        unknown = sorted(set(args.case) - known)
        if unknown:
            parser.error("unknown case: " + ", ".join(unknown))
        cases = [case for case in cases if case["id"] in args.case]
    args.cases = cases
    return args


def main(argv=None):
    args = parse_args(argv)
    args.out.mkdir(parents=True, exist_ok=True)
    name = "slop-" + datetime.now(timezone.utc).strftime("%Y-%m-%d") + ".jsonl"
    failed = False
    with (args.out / name).open("a", encoding="utf-8") as stream:
        for case in args.cases:
            result = probe(case)
            stream.write(json.dumps(result, allow_nan=False, ensure_ascii=False) + "\n")
            failed = failed or result["error"] is not None
            mark = ("error" if result["error"] else
                    "near-miss " + ("FALSE ALARM" if result["false_alarm"] else "quiet")
                    if result["expect_class"] is None else
                    ("hit" if result["hit"] else "MISS") + (" +false alarm" if result["false_alarm"] else ""))
            print("{:<30} {}".format(case["id"], mark))
    return int(failed)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    sys.exit(main())
