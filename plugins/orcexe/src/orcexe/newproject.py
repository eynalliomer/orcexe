"""Classify project state from committed paths without reading file contents."""

from fnmatch import fnmatchcase
import os
import time

from orcexe import intake


_SCAFFOLDING = ('README*', 'LICENSE*', '.gitignore', '.gitattributes', '.editorconfig')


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
