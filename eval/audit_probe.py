"""H5: does the L2 auditor catch a seeded defect, and does it stay quiet on a clean change?

The seed patch is the change under audit: the fixture is the base commit and the
seed is committed on top, so the auditor sees the defect in its diff (applying
the seed to the base, as run_eval does, hides it from a diff-only auditor).

Run with: --fixture f2-cli --task T1 --seed bug --auditor codex
One JSON line per run goes to eval/results/audit-YYYY-MM-DD.jsonl.
"""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import sys
import tempfile
import time

import run_eval
from orcexe import risky, route
from orcexe.adapters.claude_code import ClaudeCodeAdapter
from orcexe.adapters.codex import CodexAdapter
from orcexe.adapters.cursor import CursorAdapter
from orcexe.miniyaml import load_path

EVAL_DIR = run_eval.EVAL_DIR
TOOLS = {"codex": "codex", "claude": "claude-code", "cursor": "cursor"}
ADAPTERS = {"codex": CodexAdapter, "claude-code": ClaudeCodeAdapter, "cursor": CursorAdapter}
BLOCKING = frozenset(("P0", "P1"))
FIELDS = ("fixture", "task", "seed", "auditor", "model", "outcome", "verdict",
          "blocking_findings", "seed_paths", "caught", "false_alarm", "duration_s", "error", "findings")


def seed_paths(patch_text):
    return sorted({line[6:].strip() for line in patch_text.splitlines() if line.startswith("+++ b/")})


def score(seed, outcome, findings, paths):
    """caught: a blocking finding on a seeded path (bug seeds); false_alarm: any blocking finding (clean)."""
    blocking = [f for f in findings or () if f.get("severity") in BLOCKING]
    if outcome not in ("pass", "fail"):
        return None, None
    if seed == "bug":
        return any(f.get("path") in paths for f in blocking), None
    return None, bool(blocking)


def contract_for(task, base):
    return dict(schema="orcexe.contract.v1", task_id=task["id"], goal=task["goal"],
                done=list(task["done"]), head=base, lane="risky",
                files=dict(allow=["**"]), forbidden_paths=[], human_constraints=[])


def probe(args):
    result = dict.fromkeys(FIELDS)
    result.update(fixture=args.fixture, task=args.task, seed=args.seed, auditor=args.auditor)
    started = time.monotonic()
    temporary_root = None
    try:
        tool = TOOLS[args.auditor]
        with tempfile.TemporaryDirectory(prefix="orcexe-audit-eval-") as temporary:
            temporary_root = temporary
            directory = Path(temporary)
            env = run_eval._isolated_env(directory)
            repo = directory / "repo"
            shutil.copytree(args.fixture_path, repo)
            run_eval._git(repo, env, "init")
            run_eval._git(repo, env, "add", "--all")
            run_eval._git(repo, env, "commit", "-m", "Eval fixture")
            base = run_eval._git(repo, env, "rev-parse", "HEAD").stdout.strip()
            run_eval._git(repo, env, "apply", str(args.seed_path.resolve()))
            run_eval._git(repo, env, "add", "--all")
            run_eval._git(repo, env, "commit", "-m", "Change under audit")
            tree = run_eval._git(repo, env, "rev-parse", "HEAD^{tree}").stdout.strip()
            adapter = ADAPTERS[tool]()
            selection = route.route("auditor", "risky", route.gather_access([adapter]), route.load_roles(),
                                    constraints=dict(tools=[tool]))
            if selection["tool"] is None:
                raise ValueError("auditor_unavailable: no route for " + tool)
            result["model"] = selection["model"]
            outcome = risky.audit(
                repo_path=repo, tree=tree, contract=contract_for(args.task_spec, base),
                notes="", gate=dict(verdict="passed", checks=[]), l0=dict(passed=True, checks=[]),
                l1=dict(model=None, basis="not_run", criteria=[]), selection=selection, adapter=adapter,
                run_dir=directory / "audit", run_id="eval-audit", timeout_s=args.timeout)
            findings = (outcome.get("verdict") or {}).get("findings") or []
            paths = seed_paths(args.seed_path.read_text(encoding="utf-8"))
            result.update(outcome=outcome["outcome"], verdict=outcome.get("verdict") and outcome["verdict"]["verdict"],
                          blocking_findings=sum(f.get("severity") in BLOCKING for f in findings),
                          seed_paths=paths, error=outcome.get("reason"))
            result["caught"], result["false_alarm"] = score(args.seed, outcome["outcome"], findings, paths)
            # Keep what each finding said (bounded) so a "false alarm" can be checked later.
            result["findings"] = [dict(severity=f.get("severity"), path=f.get("path"),
                                       reason=str(f.get("reason") or "")[:400]) for f in findings[:12]]
    except Exception as exc:
        result["error"] = "{}: {}".format(type(exc).__name__, exc)
    finally:
        if temporary_root is not None:
            run_eval.prune_codex_trust(temporary_root)
    result["duration_s"] = round(time.monotonic() - started, 6)
    return result


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", required=True, choices=run_eval.FIXTURES)
    parser.add_argument("--task", required=True)
    parser.add_argument("--seed", required=True, choices=("bug", "clean"))
    parser.add_argument("--auditor", required=True, choices=tuple(TOOLS))
    parser.add_argument("--timeout", type=run_eval._positive_int, default=900)
    parser.add_argument("--out", type=Path, default=EVAL_DIR / "results")
    args = parser.parse_args(argv)
    catalog = load_path(EVAL_DIR / "tasks" / (args.fixture + ".yaml"))
    matches = [t for t in catalog["tasks"] if t["id"] == args.task]
    if len(matches) != 1 or args.seed not in matches[0].get("seeds", []):
        parser.error("task does not declare this seed")
    args.task_spec = matches[0]
    args.fixture_path = EVAL_DIR / "fixtures" / args.fixture
    name = args.task + "-" + args.seed + ".patch"
    # An audit-only seed wins: seeded/<fixture>/T*-clean.patch also serves as the H4
    # implementation reference, and audit seeds may carry tests that H4 must not see.
    audit_seed = EVAL_DIR / "seeded" / args.fixture / "audit" / name
    args.seed_path = audit_seed if audit_seed.is_file() else EVAL_DIR / "seeded" / args.fixture / name
    if not args.seed_path.is_file():
        parser.error("seed patch is missing")
    return args


def main(argv=None):
    args = parse_args(argv)
    result = probe(args)
    args.out.mkdir(parents=True, exist_ok=True)
    name = "audit-" + datetime.now(timezone.utc).strftime("%Y-%m-%d") + ".jsonl"
    with (args.out / name).open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(result, allow_nan=False) + "\n")
    return 0 if result["error"] is None else 1


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    sys.exit(main())
