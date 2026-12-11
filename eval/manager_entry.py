"""Evaluation only (decision 037, H1/H2): run `orcexe map|plan` with a forced manager.

    python3 eval/manager_entry.py <tool>/<model> map --full --json [...]

The manager is set in this process with route.set_evaluation_manager. There is
deliberately no environment variable or command-line flag for it: the repository
being mapped can set environment variables for the host that runs orcexe
(.claude/settings.json env, .envrc), and Codex's read-only sandbox can read the
whole disk (security review 2026-12-11). Every routing filter still applies.
"""

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugins" / "orcexe" / "src"))
from orcexe import cli, route  # noqa: E402


def main(argv):
    if len(argv) < 2 or argv[1] not in ("map", "plan"):
        print("usage: manager_entry.py <tool>/<model> map|plan [options]", file=sys.stderr)
        return 2
    try:
        route.set_evaluation_manager(argv[0])
    except ValueError as error:
        print("not_seen: " + str(error), file=sys.stderr)
        return 2
    return cli.main(argv[1:])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
