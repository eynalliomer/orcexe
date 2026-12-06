"""Install the shipped skill for hosts that read .agents/skills.

Pass HOME (the default) for user scope or a repository root for project scope.
These functions do not install tools, edit host configuration, or run commands.
"""

import errno
from pathlib import Path
import shlex

from . import exitcodes, fsio


PLUGIN = Path(__file__).resolve().parents[2]
MARKER = "<!-- orcexe:managed-skill -->"
_LAUNCHER = '"${CLAUDE_PLUGIN_ROOT}/bin/orcexe"'


def _result(action, path, reason, exit_code=exitcodes.OK, detail=None):
    result = dict(action=action, path=str(path), reason=reason, exit_code=exit_code)
    if detail is not None:
        result["detail"] = detail
    return result


def _owned(path):
    return MARKER in path.read_text(encoding="utf-8").splitlines()


def _target(base):
    return base / ".agents" / "skills" / "orcexe" / "SKILL.md"


def _check_target(action, base, path):
    # Resolve the chosen base, but never follow links beneath it. In particular,
    # even a marked file behind a link is not ours to replace or remove.
    for part in reversed((path,) + tuple(path.parents)):
        if part == base or base not in part.parents:
            continue
        if part.is_symlink():
            return _result(action, path, "unsafe_path", exitcodes.USAGE,
                           "Refusing symlink: " + str(part))
        if part != path and part.exists() and not part.is_dir():
            return _result(action, path, "unsafe_path", exitcodes.USAGE,
                           "Not a directory: " + str(part))
    if path.exists() and (not path.is_file() or not _owned(path)):
        return _result(action, path, "foreign_skill", exitcodes.USAGE,
                       "Target is not a regular skill file carrying " + MARKER)
    return None


def _claude_conflict(base):
    direct = base / ".claude" / "skills" / "orcexe"
    copies = [direct]
    if base == Path.home().resolve():
        copies.extend((base / ".claude" / "plugins").glob("**/skills/orcexe"))
    for directory in copies:
        if directory.exists() or directory.is_symlink():
            skill = directory / "SKILL.md"
            if not skill.is_file() or not _owned(skill):
                return skill
    return None


def _skill_text():
    source = (PLUGIN / "skills" / "orcexe" / "SKILL.md").read_text(encoding="utf-8")
    if not source.startswith("---\n") or "\n---\n" not in source or _LAUNCHER not in source:
        raise ValueError("Shipped skill must have YAML frontmatter and the plugin launcher")
    front, body = source.split("\n---\n", 1)
    launcher = shlex.quote(str((PLUGIN / "bin" / "orcexe").resolve()))
    return (front + "\n---\n" + MARKER + "\n" + body).replace(_LAUNCHER, launcher)


def install(base=None, *, dry_run=False):
    """Install or refresh an owned skill; refuse foreign copies before writing.

    Return action/path/reason/exit_code, with detail on refusal. An unchanged
    reinstall does not rewrite the file. dry_run performs the same preflight.
    """
    base = (Path.home() if base is None else Path(base)).resolve()
    path = _target(base)
    try:
        refusal = _check_target("install", base, path)
        if refusal is not None:
            return refusal
        conflict = _claude_conflict(base)
        if conflict is not None:
            return _result("install", path, "claude_skill_conflict", exitcodes.USAGE,
                           "Claude skill lacks orcexe's marker: " + str(conflict))
        content = _skill_text()
        if path.exists() and path.read_text(encoding="utf-8") == content:
            return _result("install", path, "already_installed")
        if dry_run:
            return _result("install", path, "would_install")
        fsio.atomic_write_text(path, content)
        return _result("install", path, "installed")
    except (OSError, UnicodeError) as error:
        return _result("install", path, "io_error", exitcodes.USAGE, str(error))
    except ValueError as error:
        return _result("install", path, "invalid_skill", exitcodes.USAGE, str(error))


def uninstall(base=None, *, dry_run=False):
    """Remove only a marked skill and its folder if empty; leave siblings alone."""
    base = (Path.home() if base is None else Path(base)).resolve()
    path = _target(base)
    try:
        refusal = _check_target("uninstall", base, path)
        if refusal is not None:
            return refusal
        if not path.exists():
            return _result("uninstall", path, "not_installed")
        if dry_run:
            return _result("uninstall", path, "would_uninstall")
        path.unlink()
        try:
            path.parent.rmdir()
        except OSError as error:
            if error.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                raise
        return _result("uninstall", path, "uninstalled")
    except (OSError, UnicodeError) as error:
        return _result("uninstall", path, "io_error", exitcodes.USAGE, str(error))


def dry_run(action="install", base=None):
    """Report an install/uninstall plan using the normal checks, without writes."""
    if action == "install":
        return install(base, dry_run=True)
    if action == "uninstall":
        return uninstall(base, dry_run=True)
    base = (Path.home() if base is None else Path(base)).resolve()
    return _result(action, _target(base), "invalid_action", exitcodes.USAGE,
                   "Expected install or uninstall")
