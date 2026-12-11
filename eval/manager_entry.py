"""Evaluation only (decision 037, H1/H2): run `orcexe map|plan` with a forced manager.

    python3 eval/manager_entry.py <tool>/<model> map --full --json [...]

The manager is set in this process with route.set_evaluation_manager. There is
deliberately no environment variable or command-line flag for it: the repository
being mapped can set environment variables for the host that runs orcexe
(.claude/settings.json env, .envrc), and Codex's read-only sandbox can read the
whole disk (security review 2026-12-11). Every routing filter still applies.
It also refuses any repository whose HEAD tree is not the tree of a commit named
by eval/manager/*.json: the whole-disk reader runs only on our own fixtures.
"""

import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugins" / "orcexe" / "src"))
from orcexe import cli, route  # noqa: E402


def _tree(repo, revision):
    completed = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "-q", revision + "^{tree}"],
                               capture_output=True, text=True, check=False)
    return completed.stdout.strip() if completed.returncode == 0 else None


def fixture_trees():
    """Trees of the commits the H1/H2 lists name, read from this checkout."""
    trees = set()
    for path in sorted((ROOT / "eval" / "manager").glob("*.json")):
        commit = json.loads(path.read_text(encoding="utf-8")).get("commit")
        tree = _tree(ROOT, commit) if isinstance(commit, str) and commit else None
        if tree:
            trees.add(tree)
    return trees


_WATCHED = ("--repo", "--tool", "--model")


def _target(arguments):
    if "--repo" in arguments[:-1]:
        return Path(arguments[arguments.index("--repo") + 1])
    return Path.cwd()


def main(argv):
    if len(argv) < 2 or argv[1] not in ("map", "plan"):
        print("usage: manager_entry.py <tool>/<model> map|plan [options]", file=sys.stderr)
        return 2
    for argument in argv[2:]:
        name = argument.partition("=")[0]
        # argparse also accepts --repo=PATH and unique prefixes (--rep PATH); only the
        # exact, separate spelling is checked below, so refuse every other form.
        if (name.startswith("--") and len(name) > 2 and any(o.startswith(name) for o in _WATCHED)
                and ("=" in argument or name not in _WATCHED)):
            print("not_seen: ambiguous_option " + name, file=sys.stderr)
            return 2
    if "--tool" in argv[2:] or "--model" in argv[2:]:
        # The forced manager is the whole choice; a flag would bypass its checks.
        print("not_seen: manager_forced_in_evaluation", file=sys.stderr)
        return 2
    if _tree(_target(argv[2:]), "HEAD") not in fixture_trees():
        print("not_seen: not_an_evaluation_fixture", file=sys.stderr)
        return 2
    try:
        route.set_evaluation_manager(argv[0])
    except ValueError as error:
        print("not_seen: " + str(error), file=sys.stderr)
        return 2
    return cli.main(argv[1:])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
