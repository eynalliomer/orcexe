#!/usr/bin/env python3
"""Offline local smoke: python3 tests/tools/smoke.py [--json] [--keep].

Install means copying the bundled plugin into a disposable HOME, then invoking
that copy's launcher; no package manager or host plugin registry is involved.
ORCEXE_SMOKE_FAKE_DIR may point to a copy of the shipped fake-cli fixtures for
fault injection. PATH contains only private fake launchers and the Python, Git
and optional sandbox prerequisites. No caller configuration is inherited.
"""

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[2]
STEPS = ("install", "doctor", "do", "uninstall")


def command(argv, cwd, env):
    return subprocess.run(list(map(str, argv)), cwd=str(cwd), env=env,
                          stdin=subprocess.DEVNULL, capture_output=True,
                          text=True, timeout=120)


def checked(argv, cwd, env):
    result = command(argv, cwd, env)
    if result.returncode:
        raise RuntimeError("{} exited {}: {}".format(
            Path(str(argv[0])).name, result.returncode,
            (result.stderr or result.stdout)[-2000:]))
    return result


def prepare(root, fakes):
    for name in ("codex", "claude", "agent", "_fake_common.py"):
        if not (fakes / name).is_file():
            raise RuntimeError("missing fake fixture: " + str(fakes / name))
    home, binaries, repo, scratch = (root / name for name in ("home", "bin", "repo", "tmp"))
    for directory in (home, binaries, repo, scratch):
        directory.mkdir()
    # Stop Git discovery even if the caller's TMPDIR lives inside a checkout.
    (root / ".git").write_text("gitdir: " + str(root / "no-repository") + "\n")
    env = {name: os.environ[name] for name in ("SystemRoot", "SYSTEMROOT", "WINDIR")
           if name in os.environ}
    env.update(
        PATH=str(binaries), HOME=str(home), USERPROFILE=str(home),
        CFFIXED_USER_HOME=str(home), CODEX_HOME=str(home / ".codex"),
        CLAUDE_CONFIG_DIR=str(home / ".claude"), CURSOR_CONFIG_DIR=str(home / ".cursor"),
        XDG_CACHE_HOME=str(home / ".cache"), XDG_CONFIG_HOME=str(home / ".config"),
        XDG_DATA_HOME=str(home / ".local/share"), ORCEXE_STATE_DIR=str(home / ".cache/orcexe"),
        APPDATA=str(home / "AppData/Roaming"), LOCALAPPDATA=str(home / "AppData/Local"),
        TMPDIR=str(scratch), TEMP=str(scratch), TMP=str(scratch),
        PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1", ORCEXE_LOAD_MAX="0",
        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
        GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="",
        # do requires nonempty identity fields. These tokens contain no address.
        GIT_AUTHOR_NAME="Smoke", GIT_COMMITTER_NAME="Smoke",
        GIT_AUTHOR_EMAIL="smoke", GIT_COMMITTER_EMAIL="smoke",
        LC_ALL="C", LANG="C")
    pairs = (("maintenance.auto", "false"), ("gc.auto", "0"))
    env["GIT_CONFIG_COUNT"] = str(len(pairs))
    for index, (key, value) in enumerate(pairs):
        env["GIT_CONFIG_KEY_%d" % index] = key
        env["GIT_CONFIG_VALUE_%d" % index] = value
    git = shutil.which("git", path=os.defpath)
    if sys.platform == "darwin":
        git = checked(["/usr/bin/xcrun", "--find", "git"], root, env).stdout.strip()
    if not git:
        raise RuntimeError("Git is required")
    # Gate subprocesses filter PYTHONDONTWRITEBYTECODE. Keep -B at the
    # executable boundary too, including Python's startup imports on macOS.
    python = binaries / "python3"
    python.write_text(
        "#!" + sys.executable + " -B\n"
        "import os, sys\n"
        "os.execv({0!r}, [{0!r}, '-B'] + sys.argv[1:])\n".format(sys.executable),
        encoding="utf-8")
    python.chmod(0o700)
    if os.name == "nt":
        (binaries / "python3.cmd").write_text('@"{}" -B %*\n'.format(sys.executable))
    prerequisites = {"git": git}
    bwrap = shutil.which("bwrap", path=os.defpath)
    if bwrap:
        prerequisites["bwrap"] = bwrap
    for name, target in prerequisites.items():
        if os.name == "nt":
            (binaries / (name + ".cmd")).write_text('@"{}" %*\n'.format(target))
        else:
            (binaries / name).symlink_to(target)
    controls = dict(ORCEXE_FAKE_SCENARIO="success", ORCEXE_FAKE_EDIT_FILE="README.md",
                    ORCEXE_FAKE_EDIT_TEXT="\nCorrected smoke documentation.\n",
                    ORCEXE_FAKE_CALLS=str(root / "fake-calls.jsonl"))
    for binary, tool in (("codex", "CODEX"), ("claude", "CLAUDE_CODE"), ("agent", "CURSOR")):
        # Production filters fake controls and bytecode settings. Set them at
        # the fixture boundary, without changing production adapters.
        wrapper = binaries / binary
        wrapper.write_text(
            "#!" + sys.executable + " -B\n"
            "import os, runpy, sys\n"
            "sys.dont_write_bytecode = True\n"
            "os.environ['PYTHONDONTWRITEBYTECODE'] = '1'\n"
            "os.environ.update({!r})\n"
            "sys.path.insert(0, {!r})\n"
            "runpy.run_path({!r}, run_name='__main__')\n".format(
                controls, str(fakes), str(fakes / binary)), encoding="utf-8")
        wrapper.chmod(0o700)
        if os.name == "nt":
            shim = binaries / (binary + ".cmd")
            shim.write_text('@"{}" -B "{}" %*\n'.format(sys.executable, wrapper))
            wrapper = shim
        env["ORCEXE_BIN_" + tool] = str(wrapper)
    checked([git, "init", "-q", "--template="], repo, env)
    (repo / "README.md").write_text("Smoke documntation.\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests/test_readme.py").write_text(
        "from pathlib import Path\nimport unittest\n"
        "class ReadmeTest(unittest.TestCase):\n"
        "    def test_readme(self):\n"
        "        self.assertIn('Smoke', Path('README.md').read_text())\n", encoding="utf-8")
    checked([git, "add", "."], repo, env)
    checked([git, "commit", "-qm", "smoke fixture"], repo, env)
    return home, repo, env


def run_smoke(keep=False):
    root = Path(tempfile.mkdtemp(prefix="orcexe-smoke-")).resolve()
    steps = {name: dict(status="NOT_SEEN", detail="not reached") for name in STEPS}
    installed = root / "home/.claude/plugins/orcexe"
    active = "install"
    try:
        fakes = Path(os.environ.get("ORCEXE_SMOKE_FAKE_DIR", ROOT / "tests/fixtures/fake-cli")).resolve()
        home, repo, env = prepare(root, fakes)
        shutil.copytree(ROOT / "plugins/orcexe", installed,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        launcher = [sys.executable, "-I", "-B", str(installed / "bin/orcexe")]
        checked(launcher + ["--help"], repo, env)
        steps["install"] = dict(status="PASS", detail="bundled plugin copied and launcher exercised")
        active = "doctor"
        result = command(launcher + ["doctor", "--no-cache", "--json"], repo, env)
        report = json.loads(result.stdout)
        if result.returncode or report["summary"]["fail"]:
            raise RuntimeError("doctor exited {}: {}".format(result.returncode, result.stdout[-2000:]))
        if not all(tool["present"] and tool["auth"] == "ok" for tool in report["tools"]):
            raise RuntimeError("doctor did not observe all three shipped fakes")
        steps["doctor"] = dict(status="PASS", detail="all fake tools ready")
        active = "do"
        probe = checked([sys.executable, "-I", "-B", "-c",
                         "import sys; sys.path.insert(0, sys.argv[1]); "
                         "from orcexe import isolation; print(isolation.backend())",
                         str(installed / "src")], repo, env)
        backend = probe.stdout.strip()
        result = command(launcher + ["do", "Fix the typo in README.md", "--repo", str(repo),
                         "--model-constraint", '{"tools":["codex"]}', "--timeout", "30", "--json"], repo, env)
        report = json.loads(result.stdout)
        accepted = backend != "none" and report.get("verdict") == "accepted" and result.returncode == 0
        unavailable = (backend == "none" and report.get("verdict") == "unverified"
                       and report.get("failed_check") == "isolation_unavailable" and result.returncode == 1)
        if (not (accepted or unavailable) or report.get("run_status") != "completed"
                or report.get("changed_files") != ["README.md"]):
            raise RuntimeError("do exited {}: {}".format(result.returncode, result.stdout[-2000:]))
        steps["do"] = dict(status="PASS", detail="{} (sandbox: {})".format(report["verdict"], backend))
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.SubprocessError) as error:
        steps[active] = dict(status="FAIL", detail=str(error))
    finally:
        if installed.exists():
            try:
                shutil.rmtree(installed)
                if installed.exists():
                    raise RuntimeError("installed plugin still present")
                steps["uninstall"] = dict(status="PASS", detail="installed plugin removed")
            except (OSError, RuntimeError) as error:
                steps["uninstall"] = dict(status="FAIL", detail=str(error))
        if not keep:
            try:
                shutil.rmtree(root)
            except OSError as error:
                steps["uninstall"] = dict(status="FAIL", detail="workspace cleanup failed: " + str(error))
    return dict(steps=steps, root=str(root), kept=keep)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="emit one JSON object")
    parser.add_argument("--keep", action="store_true", help="keep the private workspace after uninstall")
    args = parser.parse_args()
    result = run_smoke(keep=args.keep)
    if args.json:
        print(json.dumps(result))
    else:
        for step in STEPS:
            value = result["steps"][step]
            print("{}: {} — {}".format(step, value["status"], value["detail"]))
        print("Workspace: {} ({})".format(
            result["root"], "kept" if Path(result["root"]).exists() else "removed"))
    return 0 if all(value["status"] == "PASS" for value in result["steps"].values()) else 1


if __name__ == "__main__":
    sys.exit(main())
