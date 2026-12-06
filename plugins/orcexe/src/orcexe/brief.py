"""Pure string validation and rendering for .orcexe/brief.md."""

import re


SECTIONS = ('Problem', 'Users', 'Done criteria', 'Constraints',
            'Out of scope', 'Assumptions')
_HEADING = re.compile(r'^ {0,3}(#{1,2})[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*$')


def validate_brief(text):
    """Return distinct problem codes in a stable order.

    The six named level-2 headings must occur once, in SECTIONS order.
    Only '- ' and '* ' lines in Done criteria count as bullets; a level-1
    or level-2 heading ends that section. Bullet text excludes its marker
    and must be shorter than 200 characters. The brief may be 8000 characters.
    """
    headings, items = [], []
    in_done = False
    for line in text.splitlines():
        heading = _HEADING.match(line)
        if heading:
            level, title = heading.groups()
            in_done = level == '##' and title == 'Done criteria'
            if level == '##' and title in SECTIONS:
                headings.append(title)
        elif in_done and line.lstrip().startswith(('- ', '* ')):
            items.append(line.lstrip()[2:])

    problems = []
    if any(section not in headings for section in SECTIONS):
        problems.append('missing_heading')
    if headings != [section for section in SECTIONS if section in headings]:
        problems.append('heading_order')
    if 'Done criteria' in headings and not items:
        problems.append('done_empty')
    if len(items) > 5:
        problems.append('done_too_many')
    if any(len(item) >= 200 for item in items):
        problems.append('done_item_too_long')
    if len(text) > 8000:
        problems.append('too_long')
    return problems


def render_brief(fields):
    """Render the six named sections, raising ValueError for invalid content.

    fields maps section names to strings, except Done criteria, which must
    be a list of strings. Missing sections raise KeyError; wrong types raise
    TypeError. The input mapping and its bullet list are never modified.
    """
    sections = []
    for section in SECTIONS:
        body = fields[section]
        if section == 'Done criteria':
            if not isinstance(body, list) or any(not isinstance(item, str) for item in body):
                raise TypeError('Done criteria must be a list of strings')
            body = '\n'.join('- ' + item for item in body)
        elif not isinstance(body, str):
            raise TypeError(section + ' must be a string')
        sections.append('## ' + section + '\n\n' + body)
    text = '\n\n'.join(sections) + '\n'
    problems = validate_brief(text)
    if problems:
        raise ValueError(', '.join(problems))
    return text
