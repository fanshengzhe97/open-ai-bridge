#!/usr/bin/env python3
"""Standalone executable entrypoint for AI Bridge Dispatch (decoupled from Bridge sync/hooks)."""
import glob
import os
from pathlib import Path
import shutil
import subprocess
import sys


def _reexec_python311():
    if sys.version_info >= (3, 11) or os.environ.get("_AI_BRIDGE_REEXEC") == "1":
        return
    homes = [os.path.expanduser("~")]
    try:
        import pwd
        pw_home = pwd.getpwuid(os.getuid()).pw_dir
        if pw_home and pw_home not in homes:
            homes.append(pw_home)
    except Exception:
        pass
    candidates = []
    env_py = os.environ.get("AI_BRIDGE_PYTHON")
    if env_py:
        resolved_env = shutil.which(env_py) if "/" not in env_py else env_py
        if resolved_env:
            candidates.append(resolved_env)
    for name in ("python3.14", "python3.13", "python3.12", "python3.11"):
        found = shutil.which(name)
        if found:
            candidates.append(found)
    candidates.extend([
        "/opt/homebrew/bin/python3",
        "/opt/homebrew/bin/python3.14",
        "/opt/homebrew/bin/python3.13",
        "/opt/homebrew/bin/python3.12",
        "/opt/homebrew/bin/python3.11",
        "/usr/local/bin/python3",
        "/usr/local/bin/python3.14",
        "/usr/local/bin/python3.13",
        "/usr/local/bin/python3.12",
        "/usr/local/bin/python3.11",
        "/Library/Frameworks/Python.framework/Versions/3.14/bin/python3",
        "/Library/Frameworks/Python.framework/Versions/3.13/bin/python3",
        "/Library/Frameworks/Python.framework/Versions/3.12/bin/python3",
        "/Library/Frameworks/Python.framework/Versions/3.11/bin/python3",
    ])
    for home in homes:
        for minor in ("14", "13", "12", "11"):
            candidates.extend(sorted(
                glob.glob(os.path.join(home, ".local/share/uv/python/cpython-3.%s*/bin/python3" % minor)),
                reverse=True,
            ))
        candidates.extend([
            os.path.join(home, ".pyenv/shims/python3"),
            os.path.join(home, "miniforge3/bin/python3"),
            os.path.join(home, "miniconda3/bin/python3"),
            os.path.join(home, "anaconda3/bin/python3"),
            os.path.join(home, ".local/share/mise/shims/python3"),
        ])
    flags = []
    if sys.flags.isolated:
        flags.append("-I")
    if sys.dont_write_bytecode or sys.flags.dont_write_bytecode:
        flags.append("-B")
    seen = set()
    for cand in candidates:
        if not cand or cand in seen or not os.path.isfile(cand) or not os.access(cand, os.X_OK):
            continue
        seen.add(cand)
        try:
            rc = subprocess.run(
                [cand, "-I", "-B", "-c", "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            ).returncode
        except OSError:
            continue
        if rc == 0:
            os.environ["_AI_BRIDGE_REEXEC"] = "1"
            os.execv(cand, [cand, *flags, *sys.argv])
    raise SystemExit("Error: Python 3.11+ is required (set AI_BRIDGE_PYTHON or install Python 3.11+).")


_reexec_python311()

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from ai_bridge.dispatch.cli import run_cli_main

if __name__ == "__main__":
    raise SystemExit(run_cli_main())
