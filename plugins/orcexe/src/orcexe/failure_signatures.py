"""Known failure signatures as report hints only (experience pack, decision 040).

``data/experience/failure-signatures.yaml`` (closed schema
``orcexe.failure_signatures.v1``) maps structured codes that orcexe itself produces
to a one-line meaning and a one-line next step for the user. Only the human
reports of ``orcexe run``, ``orcexe task`` and ``orcexe doctor`` read it.
Routing, candidate order, attempts and acceptance never do (decision 040); a
test enforces that for route, risky, task_l1 and planning.

Matching compares exact codes: run.v1 ``tool``/``status``/``warnings``, task.v1
``state``/``reason`` and env.v1 check ``id``/``status``. No model text, regex
or free-form output is consulted, and the rendered lines carry only the
validated ASCII text of this file.
"""

from datetime import date
from pathlib import Path
import re

_DEFAULT_PATH = Path(__file__).resolve().parents[2] / 'data/experience/failure-signatures.yaml'

COMMANDS = ('run', 'task', 'doctor')
# Per command: the match keys it accepts and the one it requires.
_MATCH_KEYS = {
    'run': (('tool', 'status', 'warning'), 'warning'),
    'task': (('state', 'reason'), 'reason'),
    'doctor': (('check', 'status'), 'check'),
}
_TOOLS = ('codex', 'claude-code', 'cursor', 'gemini')
_ENTRY_KEYS = ('id', 'match', 'meaning', 'hint', 'evidence')
_ID = re.compile(r'[a-z0-9][a-z0-9-]{0,47}\Z')
_CODE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z')
_CAPS = {'meaning': 120, 'hint': 140, 'evidence': 200}
MAX_SIGNATURES = 64
MAX_HINTS = 3


def _fail(key, message):
    raise ValueError('failure-signatures: {}: {}'.format(key, message))


def _text(value, key, cap):
    # Single-line printable ASCII keeps every rendered hint terminal- and log-safe.
    if not isinstance(value, str) or not value.strip():
        _fail(key, 'expected a nonempty string')
    if any(not ' ' <= c <= '~' for c in value):
        _fail(key, 'expected single-line printable ASCII')
    if len(value) > cap:
        _fail(key, 'longer than {} characters'.format(cap))


def _closed(value, key, required, optional=()):
    if not isinstance(value, dict):
        _fail(key, 'expected a mapping')
    for name in value:
        if name not in required and name not in optional:
            _fail('{}.{}'.format(key, name), 'unknown key')
    for name in required:
        if name not in value:
            _fail('{}.{}'.format(key, name), 'required key is missing')


def _match(value, key):
    if not isinstance(value, dict) or value.get('command') not in COMMANDS:
        _fail(key + '.command', 'expected one of ' + ', '.join(COMMANDS))
    allowed, required = _MATCH_KEYS[value['command']]
    _closed(value, key, ('command', required), tuple(k for k in allowed if k != required))
    for name, item in value.items():
        if not isinstance(item, str) or not _CODE.match(item):
            _fail('{}.{}'.format(key, name), 'expected a code like permission_denied')
    if 'tool' in value and value['tool'] not in _TOOLS:
        _fail(key + '.tool', 'expected one of ' + ', '.join(_TOOLS))
    return dict(value)


def load(path=None):
    """Return the validated signatures as a tuple of dicts; ValueError otherwise."""
    from orcexe import miniyaml
    try:
        data = miniyaml.load_path(_DEFAULT_PATH if path is None else path)
    except miniyaml.MiniYamlError as error:
        _fail('<root>', str(error))
    _closed(data, 'root', ('version', 'as_of', 'evidence', 'signatures'))
    if type(data['version']) is not int or data['version'] != 1:
        _fail('version', 'expected 1 (orcexe.failure_signatures.v1)')
    _text(data['as_of'], 'as_of', 10)
    try:
        if not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', data['as_of']):
            raise ValueError
        date.fromisoformat(data['as_of'])
    except ValueError:
        _fail('as_of', 'expected a YYYY-MM-DD date')
    _text(data['evidence'], 'evidence', _CAPS['evidence'])
    items = data['signatures']
    if not isinstance(items, list) or not items or len(items) > MAX_SIGNATURES:
        _fail('signatures', 'expected 1 to {} entries'.format(MAX_SIGNATURES))
    signatures, ids, matches = [], set(), set()
    for index, item in enumerate(items):
        key = 'signatures[{}]'.format(index)
        _closed(item, key, _ENTRY_KEYS)
        if not isinstance(item['id'], str) or not _ID.match(item['id']):
            _fail(key + '.id', 'expected a lowercase kebab-case id')
        if item['id'] in ids:
            _fail(key + '.id', 'duplicate id ' + item['id'])
        ids.add(item['id'])
        rule = _match(item['match'], key + '.match')
        frozen = tuple(sorted(rule.items()))
        if frozen in matches:
            _fail(key + '.match', 'duplicate match')
        matches.add(frozen)
        for name, cap in _CAPS.items():
            _text(item[name], '{}.{}'.format(key, name), cap)
        signatures.append(dict(id=item['id'], match=rule, meaning=item['meaning'],
                               hint=item['hint'], evidence=item['evidence']))
    return tuple(signatures)


def _facts(command, observed):
    """Project only the structured codes a signature may compare."""
    if not isinstance(observed, dict):
        return None
    if command == 'run':
        warnings = observed.get('warnings')
        return dict(tool=observed.get('tool'), status=observed.get('status'),
                    warnings=tuple(w for w in warnings if isinstance(w, str))
                    if isinstance(warnings, list) else ())
    if command == 'task':
        return dict(state=observed.get('state'), reason=observed.get('reason'))
    checks = observed.get('checks')
    return dict(checks=tuple((c.get('id'), c.get('status')) for c in checks if isinstance(c, dict))
                if isinstance(checks, list) else ())


def _matches(match, facts):
    command = match['command']
    if command == 'run':
        return (match['warning'] in facts['warnings']
                and all(match[k] == facts[k] for k in ('tool', 'status') if k in match))
    if command == 'task':
        return all(match[k] == facts[k] for k in ('state', 'reason') if k in match)
    return any(check == match['check'] and ('status' not in match or status == match['status'])
               for check, status in facts['checks'])


def match(command, observed, signatures):
    """Ids of the signatures that match one report, in file order, deduplicated."""
    if command not in COMMANDS:
        raise ValueError('unknown command ' + repr(command))
    facts = _facts(command, observed)
    if facts is None:
        return []
    found = []
    for signature in signatures:
        if (signature['match']['command'] == command and signature['id'] not in found
                and _matches(signature['match'], facts)):
            found.append(signature['id'])
    return found


def _ascii_line(text, cap=160):
    clean = ''.join(c if ' ' <= c <= '~' else '?' for c in ' '.join(str(text).split()))
    return clean if len(clean) <= cap else clean[:cap - 3] + '...'


def hints(command, observed, path=None):
    """Return ``(ids, lines)`` for one report; never raises on bad data.

    At most ``MAX_HINTS`` lines, one per matched signature, each
    ``Hint: <meaning> -- <hint>``. A malformed signatures file yields no ids and
    a single visible warning line instead of a crash.
    """
    try:
        signatures = load(path)
    except (OSError, ValueError) as error:
        detail = str(error) if isinstance(error, ValueError) else type(error).__name__
        return [], ['Warning: failure signatures not loaded (' + _ascii_line(detail) + ')']
    ids = match(command, observed, signatures)[:MAX_HINTS]
    by_id = {signature['id']: signature for signature in signatures}
    lines = []
    for identifier in ids:
        line = 'Hint: {} -- {}'.format(by_id[identifier]['meaning'], by_id[identifier]['hint'])
        if line not in lines:
            lines.append(line)
    return ids, lines
