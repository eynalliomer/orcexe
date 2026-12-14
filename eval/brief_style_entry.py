"""Evaluation only (decision 111, H8): run `orcexe map|plan|answer` with a brief style.

    python3 eval/brief_style_entry.py neutral|neutral_cmd|family <orcexe arguments>

`neutral` is orcexe's own executor brief (task.build_brief). `family` keeps every
piece of it (contract, notes and feedback blocks, every rule) and only adds and
reorders guidance for the executor's model family. `neutral_cmd` is the neutral
brief plus only the family's sentence naming the gate's test command, at the
same place the family layout puts it, so layout and information separate. The renderer is set in this
process with task.set_evaluation_brief_renderer. There is deliberately no
environment variable or flag: a target repository can set environment variables
for the host that runs orcexe (.claude/settings.json env, .envrc).

Note: orcexe.brief.render_brief/validate_brief check the project brief
(.orcexe/brief.md, `orcexe new`), not the executor brief. The executor brief's
invariant is checked by task.build_brief itself (and by validate_family_brief).
"""

import shlex
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugins" / "orcexe" / "src"))
from orcexe import cli, task  # noqa: E402


STYLES = ("neutral", "neutral_cmd", "family")
COMMANDS = ("map", "plan", "answer")
# Family by executor tool. Cursor gets its own label so results stay separable,
# but renders with the OpenAI layout: ASSUMPTION (no Cursor-specific prompting
# guidance was found that says otherwise; Cursor's default model, composer-2.5,
# is not an OpenAI or Anthropic model).
FAMILIES = {"claude-code": "anthropic", "codex": "openai", "cursor": "cursor"}
_TEXT_CAP = 600


def family_of(tool):
    if tool not in FAMILIES:
        raise ValueError("no brief family for tool: " + str(tool))
    return FAMILIES[tool]


def _line(value):
    """Contract text as one bounded line (contract data is already in the brief)."""
    text = " ".join(str(value).split())
    return text if len(text) <= _TEXT_CAP else text[:_TEXT_CAP - 3] + "..."


def _facts(contract, commands):
    contract = contract if isinstance(contract, dict) else {}
    goal = _line(contract.get("goal", "")) or "see CONTRACT DATA"
    done = [_line(item) for item in contract.get("done", []) if isinstance(item, str)][:5]
    files = contract.get("files") if isinstance(contract.get("files"), dict) else {}
    allow = [_line(item) for item in files.get("allow", []) if isinstance(item, str)][:20]
    check = shlex.join(commands[0]) if commands else None
    return goal, done, allow, check


def _data_and_rules(parts):
    return (parts["contract"] + parts["notes"] + parts["feedback"]
            + "\n# Rules\n" + "".join(rule + "\n" for rule in parts["rules"]))


def _run(check):
    return "`" + check + "`" if check else "the project's tests"


OPENAI_REPORT = "Report the command and its result. End with the ORCEXE_EXIT line."


def _openai_check(check):
    return "Run " + _run(check) + ". Fix until it passes."


def _anthropic_finish(check):
    # Decision 038: the Claude executor has no Bash. Its one way to run the gate's
    # tests is orcexe's zero-argument run_tests tool, which runs this command in
    # orcexe's OS sandbox; the gate still reruns the checks itself.
    return ("\n# Before you finish\nRun the project's tests with the `run_tests` tool (no arguments; "
            "orcexe runs " + _run(check) + " in its sandbox and shows only passed or failed, never the "
            "output) and keep going until it passes. Bash is not available. Quote the tool's result in "
            "your final message, then end with the "
            "ORCEXE_EXIT line.\n")


def render_openai(parts, contract, commands):
    """Terse numbered steps; explicit files and the exact test command up front.

    Source: OpenAI Codex prompting guide (developers.openai.com/codex/prompting,
    now learn.chatgpt.com/docs/prompting, read 2026-12-11): a useful prompt
    "points to the relevant code" and "says how to verify the change"; in the CLI
    "mention paths explicitly"; the bug-fix example is numbered steps, then
    constraints; ask Codex to run the smallest relevant test suite and "Report the
    commands and results". Terseness itself: ASSUMPTION (not stated there).
    """
    goal, done, allow, check = _facts(contract, commands)
    steps = ["1. Edit only: " + (", ".join("`" + item + "`" for item in allow) or "files.allow") + ".",
             "2. Implement: " + goal,
             "3. Cover each done criterion with a test:"]
    steps += ["   - " + item for item in done]
    steps += ["4. " + _openai_check(check), "5. " + OPENAI_REPORT]
    return "# Task\n" + "\n".join(steps) + "\n\n" + _data_and_rules(parts)


def render_anthropic(parts, contract, commands):
    """Goal and constraints first, with the reason; rules; verify before finishing.

    Sources (read 2026-12-11):
    - platform.claude.com/docs/en/build-with-claude/prompt-engineering/
      claude-prompting-best-practices: "Be clear and direct"; "Add context to
      improve performance" (say why); "Ask Claude to self-check" before finishing
      (the page notes Claude Opus 5 over-verifies with this; the H8 executor is
      Sonnet 5.5). The same page says "Tell Claude what to do instead of what not
      to do", so no new "do not" lines are added: the explicit do-not list is
      orcexe's own rules, kept verbatim.
    - code.claude.com/docs/en/best-practices, "Give Claude a check to run": name
      the exact test command, "keep going until they pass", ask for evidence.
    """
    goal, done, allow, check = _facts(contract, commands)
    lines = ["# Goal", goal, "",
             "Why it matters: an automatic gate runs the project's tests and checks each done "
             "criterion below; work that only looks finished is rejected and costs another attempt.",
             "", "Done when:"]
    lines += ["- " + item for item in done] or ["- see CONTRACT DATA"]
    lines += ["", "Constraints: change only " +
              (", ".join("`" + item + "`" for item in allow) or "files.allow") +
              "; the rules below always apply.", ""]
    return "\n".join(lines) + "\n# Approved task\n" + _data_and_rules(parts) + _anthropic_finish(check)


RENDERERS = {"openai": render_openai, "cursor": render_openai, "anthropic": render_anthropic}


def neutral_brief(parts):
    return "# Approved task\n" + _data_and_rules(parts)


def neutral_cmd_renderer(parts, contract, selection, commands):
    """The neutral brief plus only the family's check sentence, in the family's place."""
    family = family_of(selection.get("tool"))
    check = _facts(contract, commands)[3]
    if family == "anthropic":
        return neutral_brief(parts) + _anthropic_finish(check)
    return "# Check\n" + _openai_check(check) + " " + OPENAI_REPORT + "\n\n" + neutral_brief(parts)


def family_renderer(parts, contract, selection, commands):
    return RENDERERS[family_of(selection.get("tool"))](parts, contract, commands)


def classify_brief(text):
    """Which style produced a brief text, from its layout markers (None if unknown)."""
    head = text.split("\n", 1)[0] + "\n"
    if head in ("# Goal\n", "# Task\n"):
        return "family"
    if head == "# Check\n" or (head == "# Approved task\n" and "\n# Before you finish\n" in text):
        return "neutral_cmd"
    return "neutral" if head == "# Approved task\n" else None


def validate_family_brief(text, parts):
    """Problems for a family brief: every neutral piece must be present verbatim."""
    required = (parts["contract"], parts["notes"], parts["feedback"]) + tuple(parts["rules"])
    problems = ["missing_piece"] if any(piece not in text for piece in required) else []
    # Data blocks keep their neutral order, and the rules follow the data.
    positions = [text.find(piece) for piece in required]
    if not problems and positions != sorted(positions):
        problems.append("piece_order")
    if len(text) > 8000 + sum(len(piece) for piece in required):
        problems.append("too_long")
    return problems


def main(argv):
    if len(argv) < 2 or argv[0] not in STYLES or argv[1] not in COMMANDS:
        print("usage: brief_style_entry.py neutral|neutral_cmd|family map|plan|answer [options]",
              file=sys.stderr)
        return 2
    task.set_evaluation_brief_renderer({"family": family_renderer, "neutral_cmd": neutral_cmd_renderer}
                                       .get(argv[0]))
    return cli.main(argv[1:])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
