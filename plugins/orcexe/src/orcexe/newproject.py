"""Classify committed project paths and build offline N1 interview forms."""

from fnmatch import fnmatchcase
import os
import re
import time

from orcexe import intake, questions


_SCAFFOLDING = ('README*', 'LICENSE*', '.gitignore', '.gitattributes', '.editorconfig')

STACKS = (
    dict(id='python-cli', label='Python CLI',
         test='python -m unittest discover', lint='ruff check .'),
    dict(id='typescript-web', label='TypeScript Web',
         test='npm test', lint='npm run lint'),
    dict(id='go-cli', label='Go CLI',
         test='GOPROXY=off GOSUMDB=off go test ./...', lint='go vet ./...'),
    dict(id='rust-cli', label='Rust CLI',
         test='cargo test --offline', lint='cargo clippy --offline -- -D warnings'),
)


def stack_unknown(brief_constraints):
    """Return a fresh stack choice, preferring labels whose words all appear.

    Matching ignores case, punctuation, and word order. Ties and unmatched
    choices retain table order; commands are data and are never executed.
    """
    words = set(re.findall(r'\w+', brief_constraints.casefold()))
    ordered = sorted(STACKS, key=lambda stack:
                     not set(re.findall(r'\w+', stack['label'].casefold())) <= words)
    return dict(question='Which starter stack should the walking skeleton use?',
                candidate_answers=[stack['label'] for stack in ordered], evidence=[])


def skeleton_goal(brief_problem, stack_id):
    """Describe the smallest tested skeleton in fewer than 600 characters.

    Long problems are shortened so the commands and CI workflow stay intact.
    This only builds text; it neither scaffolds files nor executes commands.
    """
    stack = next((stack for stack in STACKS if stack['id'] == stack_id), None)
    if stack is None:
        raise ValueError('Unknown starter stack: ' + str(stack_id))
    prefix = 'Build a walking skeleton for '
    suffix = (': add one passing test for the core behavior; '
              f"lint with `{stack['lint']}`; test with `{stack['test']}`; "
              'CI workflow `.github/workflows/ci.yml` runs both commands.')
    problem = ' '.join(brief_problem.split())
    available = 599 - len(prefix) - len(suffix)
    if len(problem) > available:
        problem = problem[:available - 1].rstrip() + '…'
    return prefix + problem + suffix


# N1 order: product, users, done criteria, constraints, exclusions. Cues are
# deliberately small, case-insensitive substring hints, not an intent parser.
# A matching cue treats that whole topic as answered by the first message.
_INTERVIEW_TOPICS = (
    (('build ', 'building ', 'create '),
     'What is being built?',
     ('Web app', 'Mobile app', 'CLI tool', 'Library')),
    (('for teachers', 'users', 'audience:'),
     'Who will use it?',
     ('Individuals', 'Teams', 'Public users')),
    (('done when', 'success criteria', 'acceptance criteria'),
     'What are up to 3 measurable done criteria?',
     ('Pass specified acceptance tests', 'Meet a specified performance target',
      'Complete a specified user workflow')),
    (('using python', 'in swift', 'stack:', 'platform:', 'budget:', 'deadline:'),
     'What constraints apply to stack, platform, budget, and time?',
     ('No fixed constraints', 'Existing stack and platform', 'Fixed budget or deadline')),
    (('out of scope', 'non-goals', 'will not include'),
     'What is out of scope?',
     ('No exclusions yet', 'Extra features', 'External integrations')),
)


def interview_unknowns(first_message):
    """Return unanswered N1 topics as fresh project-map unknowns in topic order.

    Only the documented cues in _INTERVIEW_TOPICS suppress a topic; no Git,
    filesystem, or network observations are needed.
    """
    message = first_message.casefold()
    return [dict(question=question, candidate_answers=list(answers), evidence=[])
            for cues, question, answers in _INTERVIEW_TOPICS
            if not any(cue in message for cue in cues)]


def interview_form(first_message, decisions=()):
    """Use the existing selector's cap, decisions, and deterministic form ID."""
    return questions.select(dict(unknowns=interview_unknowns(first_message)),
                            'new-project', decisions=decisions)


def project_state(repo):
    """Return 'new' for an unborn or scaffolding-only HEAD, else 'existing'.

    Only top-level scaffolding names qualify. Invalid repository paths and
    incomplete Git observations raise intake.IntakeError.
    """
    deadline = time.monotonic() + 5
    repo = intake.repository_root(repo, deadline)
    code, _ = intake._git(repo, 'rev-parse', '--verify', 'HEAD',
                          deadline=deadline, allow_failure=True)
    if code:
        return 'new'
    _, paths = intake._git(repo, 'ls-tree', '-r', '-z', '--name-only', 'HEAD',
                           deadline=deadline)
    for raw in paths.split(b'\0'):
        if not raw:
            continue
        name = os.fsdecode(raw)
        if '/' in name or not any(fnmatchcase(name, pattern) for pattern in _SCAFFOLDING):
            return 'existing'
    return 'new'
