"""Classify committed project paths and build offline N1 interview forms."""

from fnmatch import fnmatchcase
import os
import time

from orcexe import intake, questions


_SCAFFOLDING = ('README*', 'LICENSE*', '.gitignore', '.gitattributes', '.editorconfig')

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
