# Installing and removing orcexe

orcexe needs Python 3.9 or later and Git. It uses only the Python standard
library, so there is nothing to `pip install`. Get a checkout first:

```sh
git clone https://github.com/eynalliomer/orcexe
cd orcexe
```

You can run the CLI straight from the checkout:

```sh
python3 plugins/orcexe/bin/orcexe doctor
```

`doctor` checks Python, Git, disk space, the AI tools it can find and the
current host. It never installs anything, logs in or changes tool settings;
every warning comes with a fix for you to run yourself.

## Claude Code

Add the checkout (or the GitHub repository) as a plugin marketplace and install
the plugin:

```text
/plugin marketplace add /path/to/orcexe        # or: /plugin marketplace add eynalliomer/orcexe
/plugin install orcexe@orcexe
/orcexe doctor
```

To remove it:

```text
/plugin uninstall orcexe@orcexe
/plugin marketplace remove orcexe
```

## Codex and Cursor

Codex and Cursor read skills from `.agents/skills`. `orcexe host install` writes
the orcexe skill there, pointing at this checkout's launcher:

```sh
python3 plugins/orcexe/bin/orcexe host install --dry-run   # show what would happen
python3 plugins/orcexe/bin/orcexe host install             # ~/.agents/skills/orcexe/SKILL.md
python3 plugins/orcexe/bin/orcexe host install --scope project --repo /path/to/project
```

- `--scope user` (default) installs for your user account; `--scope project`
  installs into one repository's `.agents/skills`.
- It refuses, without writing anything, when another skill named `orcexe` is
  already there, or when the Claude Code plugin copy already covers the same
  scope (Cursor would otherwise load the skill twice).
- Running it again over orcexe's own earlier install is safe.
- `--json` prints the result for scripts.

To remove it:

```sh
python3 plugins/orcexe/bin/orcexe host uninstall              # add --scope/--repo as used for install
```

`uninstall` deletes only a file carrying orcexe's marker, and the then-empty
`orcexe` folder. Other skills are left untouched.

If you move or delete the checkout, run `host uninstall` and `host install`
again from the new location: the installed skill names the launcher's path.

## Cleaning up after runs

orcexe keeps its working files inside each repository (`.orcexe/`, excluded from
Git) and in `${ORCEXE_STATE_DIR:-~/.cache/orcexe}`. List what can be removed,
then remove it:

```sh
python3 plugins/orcexe/bin/orcexe clean            # dry run: lists worktrees, old runs, expired leases
python3 plugins/orcexe/bin/orcexe clean --apply
```

`clean` only touches paths orcexe created. To remove orcexe completely, uninstall
the host skills and plugin as above, run `clean --apply` in each repository you
used it in, then delete `~/.cache/orcexe` and the checkout.

## Platforms

| Platform | Status | Notes |
|---|---|---|
| macOS | Supported | Tested on Apple Silicon with the system Python 3.9 and Python 3.13. |
| Linux | Supported | Tested on Ubuntu with Python 3.9 and 3.13. |
| Windows | Experimental | Not yet supported: some locking code is POSIX-only and the test suite does not pass. Use WSL instead. |

orcexe does not send telemetry. It calls AI tools only through the CLIs you
already have installed and signed in to.
