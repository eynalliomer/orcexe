"""Classify committed project paths and build offline new-project steps."""

from fnmatch import fnmatchcase
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

from orcexe import exitcodes, fsio, gitutil, intake, mapping, published, questions, slop
from orcexe.brief import render_brief, validate_brief


_SCAFFOLDING = ('README*', 'LICENSE*', '.gitignore', '.gitattributes', '.editorconfig')
CONTINUE_TO_PLAN = object()

_DEFAULT_STACKS = Path(__file__).resolve().parents[2] / 'data/experience/stacks.yaml'
_STACK_KEYS = ('id', 'label', 'test', 'lint')


def load_stacks(path=None):
    """Load the closed orcexe.stacks.v1 table (experience pack, 0.5f N2).

    Every stack has exactly id, label, test and lint as nonempty single-line
    strings; ids and labels are unique. Any other shape raises ValueError.
    """
    from orcexe import miniyaml
    try:
        data = miniyaml.load_path(_DEFAULT_STACKS if path is None else path)
    except miniyaml.MiniYamlError as error:
        raise ValueError('stacks: ' + str(error)) from error
    if (not isinstance(data, dict) or set(data) != {'version', 'stacks'}
            or type(data['version']) is not int or data['version'] != 1
            or not isinstance(data['stacks'], list) or not data['stacks']):
        raise ValueError('stacks: expected version 1 and a nonempty stacks list')
    stacks = []
    for index, item in enumerate(data['stacks']):
        if (not isinstance(item, dict) or set(item) != set(_STACK_KEYS) or any(
                not isinstance(item[key], str) or not item[key].strip()
                or any(ord(c) < 32 for c in item[key]) for key in _STACK_KEYS)):
            raise ValueError('stacks[{}]: expected id, label, test, lint strings'.format(index))
        stacks.append({key: item[key] for key in _STACK_KEYS})
    for key in ('id', 'label'):
        if len({stack[key] for stack in stacks}) != len(stacks):
            raise ValueError('stacks: duplicate ' + key)
    return tuple(stacks)


STACKS = load_stacks()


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


def next_step(first_message, decisions=()):
    """Return the next pure, deterministic new-project step.

    Questions carry the interview form; stack carries a form and brief;
    skeleton carries the brief, stack id in ``stack``, and skeleton ``goal``.
    No files are created and no skeleton commands are executed.
    """
    form = interview_form(first_message, decisions)
    if form['questions']:
        return dict(kind='questions', form=form)

    # Match selector assumptions by topic text, never by their sorted position.
    # One-line, bounded answers cannot inject headings or exceed the brief cap,
    # even when all five topics also need an assumption bullet.
    def answer_text(value):
        value = ' '.join(value.split())[:800]
        return '\\' + value if value.startswith('#') else value

    message = answer_text(first_message)
    answers = {topic: message for _, topic, _ in _INTERVIEW_TOPICS}
    assumed = {item['text']: item for item in form['assumptions']}
    assumptions = []
    for unknown in interview_unknowns(first_message):
        topic = unknown['question']
        item = assumed[topic]
        answers[topic] = answer_text(item['assumed'])
        if item['reason'] != 'decided':
            assumptions.append('- ' + topic + ': ' + answers[topic])
    problem, users, done, constraints, exclusions = (
        answers[topic] for _, topic, _ in _INTERVIEW_TOPICS)
    problem = problem or message
    brief = render_brief({
        'Problem': problem,
        'Users': users,
        'Done criteria': [done[:199]],
        'Constraints': constraints,
        'Out of scope': exclusions,
        'Assumptions': '\n'.join(assumptions) or 'None',
    })
    stack_form = questions.select(dict(unknowns=[stack_unknown(constraints)]),
                                  'new-project', decisions=decisions)
    chosen = next((item for item in stack_form['assumptions']
                   if item['reason'] == 'decided'), None)
    if chosen is None:
        return dict(kind='stack', form=stack_form, brief=brief)
    label = chosen['assumed']
    stack = next((item['id'] for item in STACKS if item['label'] == label), None)
    if stack is None:
        raise ValueError('Unknown starter stack: ' + label)
    return dict(kind='skeleton', brief=brief, stack=stack,
                goal=skeleton_goal(problem, stack))


def _matching_skeleton(directory, goal):
    """Return the saved stack and brief only for an unchanged skeleton goal."""
    path = directory / 'skeleton.json'
    brief_path = directory / 'brief.md'
    try:
        if path.is_symlink() or brief_path.is_symlink():
            return None
        saved = fsio.read_json(path)
        if (not isinstance(saved, dict)
                or set(saved) != {'schema', 'stack', 'goal', 'brief_sha256'}
                or saved['schema'] != 'orcexe.skeleton.v1'
                or saved['goal'] != goal):
            return None
        stack = next((item for item in STACKS if item['id'] == saved['stack']), None)
        if stack is None:
            return None
        raw = brief_path.read_bytes()
        if saved['brief_sha256'] != hashlib.sha256(raw).hexdigest():
            return None
        text = raw.decode('utf-8')
        if validate_brief(text):
            return None
        return stack, text
    except (OSError, ValueError, RecursionError):
        return None


def _write_starter_map(repo, directory, head, stack, text):
    """Publish the CLI-owned starter shape using only model-free observations."""
    u1 = intake.scan(repo)[1]
    quality = slop.scan(repo)[1]
    # Saved briefs are rendered by next_step with these canonical headings.
    problem = text.split('## Problem\n', 1)[1].split('\n## Users\n', 1)[0].strip()
    result = dict(
        schema='orcexe.project_map.v1', intake_sha=head,
        stack=[dict(name=stack['label'], version=None, evidence=[])],
        architecture=dict(summary=problem, evidence=[], modules=[]),
        commands={kind: dict(status='unknown' if any(c['kind'] == kind for c in u1['commands']) else 'missing',
                             candidates=[c['id'] for c in u1['commands'] if c['kind'] == kind]) for kind in mapping.KINDS},
        risk_map=[], do_not_touch=[], conventions=[], unknowns=[],
        quality=dict(slop_report='.orcexe/slop-report.md', counts=quality['counts']),
        history='.orcexe/history.md', direction='.orcexe/direction.md',
        history_sentences=[], direction_sentences=dict(stated=[], inferred=[], conflicts=[]),
        dropped=dict(count=0, items=[]), manager=dict(tool=None, model=None, starter=True))
    texts = {
        'project-map.json': json.dumps(result, ensure_ascii=False, indent=2) + '\n',
        'project-map.md': mapping.render_map(result),
        'history.md': mapping.render_sentences('History', {'': []}),
        'direction.md': mapping.render_sentences('Direction', result['direction_sentences']),
    }
    fsio.require_main_orcexe(repo)
    outputs, _ = published.prepare(directory, texts, published.read(directory))
    mapping.publish(directory, outputs)


def plan_new_project(repo, goal, out=sys.stdout, err=sys.stderr) -> int:
    """Publish an interview step, or return CONTINUE_TO_PLAN after a starter map."""
    from orcexe import planning

    try:
        repo, directory, head = mapping.repository_context(repo)
        saved = _matching_skeleton(directory, goal) if head is not None else None
        if saved is not None:
            _write_starter_map(repo, directory, head, *saved)
            return CONTINUE_TO_PLAN
        decisions = [d for d in questions.read_decisions(directory)
                     if d.get('schema') == 'orcexe.decision.v1'
                     and d.get('kind') not in planning.DECISION_KINDS + (planning.CONTRACT_KIND,)]
        step = next_step(goal, decisions)
        if step['kind'] in ('questions', 'stack'):
            form = dict(step['form'], head=head)
            form['form_id'] = questions.form_hash(form)
            fsio.require_main_orcexe(repo)
            fsio.atomic_write_json(directory / 'form.json', form, mode=0o600)
            print(questions.render(form), file=out)
            print('not_seen: questions_pending', file=err)
            return planning.EXIT_REASONS['questions_pending']

        if validate_brief(step['brief']):
            raise ValueError('internal_error')
        fsio.require_main_orcexe(repo)
        fsio.atomic_write_text(directory / 'brief.md', step['brief'], mode=0o600)
        fsio.atomic_write_json(directory / 'skeleton.json', dict(
            schema='orcexe.skeleton.v1', stack=step['stack'], goal=step['goal'],
            brief_sha256=hashlib.sha256(step['brief'].encode('utf-8')).hexdigest()), mode=0o600)
        print('Stack: ' + step['stack'], file=out)
        print(step['goal'], file=out)
        # Keep the suggested command safe to paste into a shell, including the
        # backticks in skeleton_goal's lint and test commands.
        quoted_goal = step['goal'].replace('\\', '\\\\').replace('"', '\\"')
        quoted_goal = quoted_goal.replace('$', '\\$').replace('`', '\\`')
        print('orcexe plan --goal "' + quoted_goal + '"', file=out)
        return exitcodes.OK
    except fsio.OrcexeDirError:
        reason = 'orcexe_invalid'
    except OSError:
        reason = 'write_failed'
    except (ValueError, intake.IntakeError, gitutil.GitError) as error:
        reason = str(error) if str(error) in planning.EXIT_REASONS else 'internal_error'
    print('not_seen: ' + reason, file=err)
    return planning.EXIT_REASONS[reason]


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


def _user_git(repo, *args, index=None, identity=None, allow_failure=False):
    """Use user identity config without inheriting unrelated Git overrides."""
    allowed = {'PATH', 'HOME', 'USER', 'LOGNAME', 'LANG', 'XDG_CONFIG_HOME',
               'GIT_CONFIG_GLOBAL', 'GIT_CONFIG_NOSYSTEM', 'GIT_AUTHOR_NAME',
               'GIT_AUTHOR_EMAIL', 'GIT_COMMITTER_NAME', 'GIT_COMMITTER_EMAIL'}
    env = {setting: value for setting, value in os.environ.items()
           if setting in allowed or setting.startswith('LC_')}
    if index is not None:
        env['GIT_INDEX_FILE'] = str(index)
    if identity is not None:
        env.update(identity)
    argv = ['git', '-c', 'core.hooksPath=' + os.devnull,
            '-c', 'core.fsmonitor=false', '-c', 'user.useConfigOnly=true',
            '-c', 'commit.gpgSign=false']
    try:
        result = subprocess.run(argv + list(args), cwd=str(repo), env=env,
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise intake.IntakeError('Incomplete Git operation: ' + args[0]) from error
    if (result.returncode and not allow_failure or
            len(result.stdout) > 16 * 1024 * 1024 or len(result.stderr) > 16 * 1024 * 1024):
        raise intake.IntakeError('Incomplete Git operation: ' + args[0])
    return result.returncode, result.stdout


def ensure_initial_commit(repo):
    """Create an empty root commit on unborn HEAD, leaving the index untouched.

    Return the new commit id, or None when HEAD already resolves. Missing or
    invalid user identity raises IntakeError before a commit is attempted.
    """
    deadline = time.monotonic() + 5
    repo = intake.repository_root(repo, deadline)
    code, _ = intake._git(repo, 'rev-parse', '--verify', 'HEAD',
                          deadline=deadline, allow_failure=True)
    if not code:
        return None

    def config(setting):
        code, value = _user_git(repo, 'config', '--get', setting, allow_failure=True)
        if code == 1:
            return None
        if code:
            raise intake.IntakeError('Cannot resolve Git identity: ' + setting)
        return value.decode('utf-8').rstrip('\n')

    user = {field: config('user.' + field) for field in ('name', 'email')}
    identity = {}
    for role in ('author', 'committer'):
        for field in ('name', 'email'):
            setting = 'GIT_' + role.upper() + '_' + field.upper()
            if setting in os.environ:
                value = os.environ[setting]
            else:
                value = config(role + '.' + field)
                if value is None:
                    value = user[field]
            if value is None or not value.strip() or any(c in value for c in '\n\r\0'):
                raise intake.IntakeError('Missing or invalid Git identity: user.' + field)
            identity[setting] = value

    with tempfile.TemporaryDirectory(prefix='orcexe-initial-') as scratch:
        _user_git(repo, 'commit', '--quiet', '--allow-empty', '--no-verify',
                  '-m', 'orcexe: initial commit', index=Path(scratch) / 'index',
                  identity=identity)
    _, commit = _user_git(repo, 'rev-parse', '--verify', 'HEAD')
    return commit.decode('ascii').strip()
