"""Install, migrate or remove AI Bridge's skill entries (plus Antigravity-only codex-dispatch)."""
from __future__ import annotations

import argparse
import glob
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile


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


if __name__ == "__main__":
    _reexec_python311()


REPO = Path(__file__).resolve().parents[1]
SKILL = REPO / "skills/ai-bridge/SKILL.md"
DISPATCH_SKILL = REPO / "skills/codex-dispatch/SKILL.md"
SKILL_CLIENTS = {
    "ai-bridge": ("codex", "antigravity"),
    "codex-dispatch": ("antigravity",),
}
if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(REPO / "src"))

from ai_bridge.path_identity import same_alias_path
from ai_bridge.skill_links import ROOTS, entry_state, valid_source


def _create(client, entry, source):
    entry.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if entry_state(client, entry, source) != "absent":
        raise ValueError("技能入口已变化，未覆盖")
    if client == "codex":
        entry.symlink_to(source.parent, target_is_directory=True)
    else:
        entry.mkdir(mode=0o700)
        try:
            (entry / "SKILL.md").symlink_to(source)
        except BaseException:
            entry.rmdir()
            raise


def _remove(client, entry, source):
    if entry_state(client, entry, source) not in {"enabled", "legacy", "broken"}:
        return
    if entry.is_symlink():
        # Never unlink SKILL.md through a directory link: it is the shared source.
        entry.unlink()
    else:
        (entry / "SKILL.md").unlink()
        if not any(entry.iterdir()):
            entry.rmdir()


def _upgrade(entry, source):
    """Keep the original folder intact until the replacement has been verified."""
    staging = Path(tempfile.mkdtemp(prefix=".ai-bridge-", dir=entry.parent))
    saved = staging / "legacy"
    try:
        if entry_state("codex", entry, source) != "legacy":
            raise ValueError("旧技能入口已变化，未覆盖")
        entry.rename(saved)
        try:
            if entry_state("codex", saved, source) != "legacy":
                raise ValueError("旧技能目录含其他内容，未迁移")
            _create("codex", entry, source)
            if (entry_state("codex", entry, source) != "enabled" or not valid_source(source)
                    or not (entry / "SKILL.md").samefile(source)):
                raise ValueError("Codex 技能升级验证失败")
        except BaseException:
            if entry.is_symlink() and (
                entry.readlink() == source.parent
                or (sys.platform == "darwin" and entry.readlink().is_absolute() and same_alias_path(entry.readlink(), source.parent))
            ):
                entry.unlink()
            if not entry.is_symlink() and not entry.exists():
                saved.rename(entry)
            raise
        _remove("codex", saved, source)
    finally:
        # A concurrent change must never cause deletion of an unknown file.
        if not any(staging.iterdir()):
            staging.rmdir()


def manage(
    home: Path,
    action: str,
    source=SKILL,
    client: str | None = None,
    *,
    skill_name: str = "ai-bridge",
):
    """No overwrites. Upgrade only an exact old file link with no sibling files."""
    home = home.resolve(strict=True)
    if action not in ("status", "enable", "disable"):
        raise ValueError("操作不支持")
    if skill_name not in SKILL_CLIENTS:
        raise ValueError(f"技能不支持: {skill_name}")
    if client is not None and client not in ROOTS:
        raise ValueError(f"客户端不支持: {client}")
    allowed = SKILL_CLIENTS[skill_name]
    selected = [c for c in ([client] if client is not None else list(ROOTS)) if c in allowed]
    if not selected:
        return {}
    targets = {c: home / ROOTS[c] / skill_name for c in selected}
    status = {c: entry_state(c, entry, source) for c, entry in targets.items()}
    if action == "status":
        return status
    if action == "enable":
        if not valid_source(source, expected_name=skill_name):
            raise ValueError("技能源文件不可用或源目录含有其他文件")
        if any(state in ("conflict", "broken") for state in status.values()):
            raise ValueError("已有同名目录或路径含非预期链接，未改动")
        created = []
        try:
            for c, entry in targets.items():
                if status[c] != "absent":
                    continue
                _create(c, entry, source)
                created.append((c, entry))
                if entry_state(c, entry, source) != "enabled" or not (entry / "SKILL.md").samefile(source):
                    raise ValueError("技能入口验证失败")
            if status.get("codex") == "legacy":
                _upgrade(targets["codex"], source)
        except BaseException:
            for c, entry in reversed(created):
                _remove(c, entry, source)
            raise
    else:
        for c, entry in targets.items():
            _remove(c, entry, source)
    return manage(home, "status", source, client=client, skill_name=skill_name)


def _record_skill_snapshot(snap_dir, key, client, skill_name, before_state):
    folder = Path(snap_dir)
    st = folder.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o700:
        raise OSError("无效的技能快照目录")
    payload = json.dumps({
        "key": key,
        "client": client,
        "skill_name": skill_name,
        "before_state": before_state,
    }, ensure_ascii=False).encode("utf-8")
    with tempfile.TemporaryDirectory(dir=folder, prefix=".snap-") as tmpdir:
        tmp = Path(tmpdir) / f"{key}.skill_snapshot.json"
        tmp.write_bytes(payload)
        tmp.chmod(0o600)
        os.replace(tmp, folder / f"{key}.skill_snapshot.json")


def _restore_legacy_codex(entry: Path, src: Path):
    # Recheck the parent as well as the target after an external install step.
    if entry_state("codex", entry, src) in {"enabled", "broken"} and entry.is_symlink():
        entry.unlink()
        entry.mkdir(mode=0o700)
        (entry / "SKILL.md").symlink_to(src)


def rollback_skill_snapshots(home: Path, snap_dir: Path, *, repo: Path = REPO):
    """Roll back only skill entries actually created or upgraded by this install invocation."""
    home = home.resolve(strict=True)
    sources = {
        "ai-bridge": repo / "skills/ai-bridge/SKILL.md",
        "codex-dispatch": repo / "skills/codex-dispatch/SKILL.md",
    }
    for snap_path in sorted(snap_dir.glob("*.skill_snapshot.json")):
        try:
            snap = json.loads(snap_path.read_text(encoding="utf-8"))
            client = snap["client"]
            skill_name = snap["skill_name"]
            before_state = snap["before_state"]
            if client not in SKILL_CLIENTS[skill_name]:
                continue
            src = sources[skill_name]
            entry = home / ROOTS[client] / skill_name
        except (OSError, ValueError, KeyError, TypeError):
            continue
        try:
            if before_state == "absent":
                if entry_state(client, entry, src) == "enabled":
                    _remove(client, entry, src)
            elif before_state == "legacy" and client == "codex":
                _restore_legacy_codex(entry, src)
        except OSError:
            pass


def manage_all(
    home: Path,
    action: str,
    *,
    client: str | None = None,
    repo: Path = REPO,
    skill: str = "all",
):
    """Share preflight, snapshots and rollback across full and scoped installs."""
    home = home.resolve(strict=True)
    if action not in ("status", "enable", "disable"):
        raise ValueError("操作不支持")
    if client is not None and client not in ROOTS:
        raise ValueError(f"客户端不支持: {client}")
    if skill != "all" and skill not in SKILL_CLIENTS:
        raise ValueError(f"技能不支持: {skill}")
    if skill == "codex-dispatch" and client == "codex":
        raise ValueError("codex-dispatch 仅支持 Antigravity")

    ai_src = repo / "skills/ai-bridge/SKILL.md"
    dispatch_src = repo / "skills/codex-dispatch/SKILL.md"
    items: list[tuple[str, str, str, Path, Path]] = []
    if skill != "codex-dispatch":
        for c in ([client] if client is not None else list(ROOTS)):
            items.append((c, "ai-bridge", c, home / ROOTS[c] / "ai-bridge", ai_src))
    if skill != "ai-bridge" and client != "codex":
        dispatch_entry = home / ROOTS["antigravity"] / "codex-dispatch"
        if (skill == "codex-dispatch" or dispatch_src.exists()
                or entry_state("antigravity", dispatch_entry, dispatch_src) != "absent"):
            items.append(("codex-dispatch", "codex-dispatch", "antigravity", dispatch_entry, dispatch_src))

    status = {key: entry_state(c, entry, src) for key, _, c, entry, src in items}
    if action == "status":
        return status
    if action == "enable":
        checked_sources: set[tuple[str, Path]] = set()
        for _, name, _, _, src in items:
            pair = (name, src)
            if pair in checked_sources:
                continue
            if not valid_source(src, expected_name=name):
                raise ValueError("技能源文件不可用或源目录含有其他文件")
            checked_sources.add(pair)
        if any(state in ("conflict", "broken") for state in status.values()):
            raise ValueError("已有同名目录或路径含非预期链接，未改动")
        created: list[tuple[str, Path, Path]] = []
        upgraded: list[tuple[Path, Path]] = []
        changed_meta: list[tuple[str, str, str, str]] = []
        snap_dir = os.environ.get("AI_BRIDGE_SKILL_SNAPSHOT_DIR")
        try:
            for key, skill_name, c, entry, src in items:
                if status[key] != "absent":
                    continue
                _create(c, entry, src)
                created.append((c, entry, src))
                if entry_state(c, entry, src) != "enabled" or not (entry / "SKILL.md").samefile(src):
                    raise ValueError("技能入口验证失败")
                changed_meta.append((key, c, skill_name, "absent"))
            for key, skill_name, c, entry, src in items:
                if c == "codex" and status[key] == "legacy":
                    _upgrade(entry, src)
                    upgraded.append((entry, src))
                    changed_meta.append((key, c, skill_name, "legacy"))
            if snap_dir:
                for key, c, skill_name, before_state in changed_meta:
                    _record_skill_snapshot(snap_dir, key, c, skill_name, before_state)
        except BaseException:
            for entry, src in reversed(upgraded):
                try:
                    _restore_legacy_codex(entry, src)
                except OSError:
                    pass
            for c, entry, src in reversed(created):
                try:
                    _remove(c, entry, src)
                except OSError:
                    pass
            raise
    else:
        for _, _, c, entry, src in items:
            _remove(c, entry, src)
    return manage_all(home, "status", client=client, repo=repo, skill=skill)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="管理 WSL 用户级 AI Bridge 与 Antigravity codex-dispatch 技能入口")
    parser.add_argument("action", choices=["status", "enable", "disable"])
    parser.add_argument("--client", choices=list(ROOTS), default=None)
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--skill", choices=["all", *SKILL_CLIENTS])
    scope.add_argument("--no-dispatch", dest="selection", action="store_const", const="ai-bridge")
    scope.add_argument("--dispatch-only", dest="selection", action="store_const", const="codex-dispatch")
    args = parser.parse_args()
    selection = args.selection or args.skill or "all"
    if selection == "codex-dispatch" and args.client == "codex":
        parser.error("codex-dispatch 仅支持 Antigravity")
    os.umask(0o077)
    try:
        if args.action == "enable":
            if selection != "codex-dispatch" and not os.access(REPO / "ai-bridge", os.X_OK):
                raise ValueError("缺少可执行的 ai-bridge 入口，请检查源码和执行权限")
            if (selection != "ai-bridge" and args.client != "codex"
                    and (selection == "codex-dispatch" or DISPATCH_SKILL.exists())
                    and not (REPO / "scripts/dispatch.py").is_file()):
                raise ValueError("缺少 Dispatch 入口 scripts/dispatch.py，请检查源码")
        out = manage_all(Path.home(), args.action, client=args.client, skill=selection)
        if args.skill == "codex-dispatch":
            # Keep the original single-skill CLI's client-keyed JSON.
            out = {"antigravity": out["codex-dispatch"]}
        print(json.dumps(out))
    except (OSError, ValueError, RuntimeError) as error:
        raise SystemExit(str(error))
