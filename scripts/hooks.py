"""Install only the optional on-demand handoff hooks. Never grant client trust."""
import argparse
import base64
import glob
import json
import os
from pathlib import Path
import shlex
from shlex import quote
import shutil
import stat
import subprocess
import sys
import tempfile

FILES = {"codex": ".codex/hooks.json", "antigravity": ".gemini/config/hooks.json"}
SCRIPT = Path(__file__).resolve().with_name("handoff.py")


def _resolve_command_path(path: str) -> str | None:
    if not path:
        return None
    if "/" not in path:
        return shutil.which(path)
    return path


def _trusted_executable(path: str) -> bool:
    target = _resolve_command_path(path)
    if not target:
        return False
    try:
        resolved = Path(target).resolve(strict=True)
        st = resolved.stat()
    except (OSError, RuntimeError):
        return False
    if not (stat.S_ISREG(st.st_mode) and os.access(resolved, os.X_OK) and st.st_uid in (0, os.getuid())):
        return False
    if st.st_mode & 0o002:
        return False
    if st.st_mode & 0o020:
        # Official Python.org macOS .pkg installer sets /Library/Frameworks/Python.framework to root:admin 0775.
        if not (
            sys.platform == "darwin"
            and st.st_uid == 0
            and st.st_gid == 80
            and resolved.is_relative_to(Path("/Library/Frameworks/Python.framework"))
        ):
            return False
    return True


def _is_python311(path: str) -> bool:
    target = _resolve_command_path(path)
    if not target or not _trusted_executable(target):
        return False
    try:
        rc = subprocess.run(
            [target, "-I", "-B", "-c", "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        ).returncode
        return rc == 0
    except OSError:
        return False


def resolve_hook_python() -> str:
    """Resolve a stable, trusted Python 3.11+ interpreter path for client hooks.json."""
    for env_key in ("AI_BRIDGE_HOOK_PYTHON", "AI_BRIDGE_PYTHON"):
        override = os.environ.get(env_key)
        if override:
            found = _resolve_command_path(override)
            return os.path.abspath(found) if found else override
    if sys.platform.startswith("linux") or _is_python311("/usr/bin/python3"):
        return "/usr/bin/python3"
    homes = [str(Path.home())]
    try:
        import pwd
        pw_home = pwd.getpwuid(os.getuid()).pw_dir
        if pw_home and pw_home not in homes:
            homes.append(pw_home)
    except Exception:
        pass
    candidates: list[str] = [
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
    ]
    for name in ("python3.14", "python3.13", "python3.12", "python3.11"):
        found = shutil.which(name)
        if found:
            candidates.append(found)
    for home in homes:
        for minor in ("14", "13", "12", "11"):
            candidates.extend(sorted(
                glob.glob(os.path.join(home, f".local/share/uv/python/cpython-3.{minor}*/bin/python3")),
                reverse=True,
            ))
        candidates.extend([
            os.path.join(home, ".pyenv/shims/python3"),
            os.path.join(home, "miniforge3/bin/python3"),
            os.path.join(home, "miniconda3/bin/python3"),
            os.path.join(home, "anaconda3/bin/python3"),
            os.path.join(home, ".local/share/mise/shims/python3"),
        ])
    seen: set[str] = set()
    for cand in candidates:
        if not cand or cand in seen:
            continue
        seen.add(cand)
        if _is_python311(cand):
            return os.path.abspath(cand)
    if sys.version_info >= (3, 11) and _trusted_executable(sys.executable):
        return os.path.abspath(sys.executable)
    return "/usr/bin/python3"


HOOK_PYTHON = resolve_hook_python()


def _object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Hook 配置包含重复键")
    return obj


def _read(path):
    if path.resolve() != path:
        raise ValueError("Hook 配置路径不能含符号链接")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None, 0o600
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
        raise ValueError("Hook 配置必须是当前用户的普通文件")
    return path.read_bytes(), stat.S_IMODE(info.st_mode)


def _write(path, previous, target):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    data, mode = target
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".ai-bridge-") as folder:
        tmp = Path(folder) / "hooks.json"
        if data is not None:
            tmp.write_bytes(data)
            tmp.chmod(mode)
        if _read(path) != previous:
            raise ValueError("Hook 配置已被其他程序更新，未覆盖")
        if data is None:  # restore a previously missing file during rollback
            path.unlink()
        elif previous[0] is None:
            os.link(tmp, path)
        else:
            os.replace(tmp, path)


def _same_alias_path(a: str, b: str) -> bool:
    if a == b:
        return True
    if sys.platform != "darwin" or not a or not b:
        return False
    pa, pb = Path(a), Path(b)
    try:
        if not pa.is_absolute() or not pb.is_absolute():
            return False
        if ".." in pa.parts or ".." in pb.parts:
            return False
        if pa.resolve() != pa or pb.resolve() != pb:
            return False
        return os.path.samefile(pa, pb)
    except (OSError, RuntimeError):
        return False


def _managed_command_matches(cmd, client, script):
    if not isinstance(cmd, str):
        return False
    try:
        parts = shlex.split(cmd)
    except ValueError:
        return False
    return (
        len(parts) == 4
        and parts[1] == "-IB"
        and parts[3] == client
        and _same_alias_path(parts[2], str(script))
    )


def _same_handler_command(cmd, py, script, client):
    if not isinstance(cmd, str):
        return False
    try:
        parts = shlex.split(cmd)
    except ValueError:
        return False
    return (
        len(parts) == 4
        and parts[1] == "-IB"
        and parts[3] == client
        and (parts[0] == py or _same_alias_path(parts[0], py))
        and _same_alias_path(parts[2], str(script))
    )


def _managed_codex_entry(entry, client, script):
    if not isinstance(entry, dict):
        return False
    if client == "codex-compact":
        if set(entry.keys()) != {"matcher", "hooks"} or entry.get("matcher") != "^compact$":
            return False
    elif set(entry.keys()) != {"hooks"}:
        return False
    items = entry.get("hooks")
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
        return False
    h = items[0]
    allowed_keys = {"type", "command", "timeout"}
    if client == "codex" and "additionalContextLimit" in h:
        if h["additionalContextLimit"] != 5000:
            return False
        allowed_keys = allowed_keys | {"additionalContextLimit"}
    return (
        set(h.keys()) == allowed_keys
        and h.get("type") == "command"
        and h.get("timeout") == 5
        and _managed_command_matches(h.get("command"), client, script)
    )


def _managed_ag_entry(entry, script):
    if not isinstance(entry, dict) or set(entry.keys()) != {"enabled", "PreInvocation"}:
        return False
    if entry.get("enabled") is not True:
        return False
    items = entry.get("PreInvocation")
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
        return False
    h = items[0]
    return (
        set(h.keys()) == {"type", "command", "timeout"}
        and h.get("type") == "command"
        and h.get("timeout") == 5
        and _managed_command_matches(h.get("command"), "antigravity", script)
    )


def _edit(config, client, action, script, python_bin=None):
    py = python_bin or HOOK_PYTHON
    command = f"{quote(py)} -IB {quote(str(script))} {client}"
    handler = {"type": "command", "command": command, "timeout": 5}
    if client in ("codex", "codex-compact"):
        original = {"hooks": [handler]}
        # Raise only the client-side spill threshold. Bridge still caps the
        # rendered preview in bytes. The small compaction note needs no change.
        group = {"hooks": [dict(handler, additionalContextLimit=5000)]}
        event = "UserPromptSubmit"
        if client == "codex-compact":
            event = "SessionStart"
            group = dict(original, matcher="^compact$")
        hooks = config.setdefault("hooks", {})
        if not isinstance(hooks, dict):
            raise ValueError("Codex hooks 格式无效")
        entries = hooks.get(event, [])
        if not isinstance(entries, list):
            raise ValueError(f"{event} 格式无效")
        matches = [entry for entry in entries if "scripts/handoff.py" in json.dumps(entry)]
        if client == "codex" and matches == [original]:
            if action == "status":
                return "limited"
            if action == "enable":
                entries[entries.index(original)] = group
                return "configured"
            group = original
        elif len(matches) == 1 and matches != [group] and _managed_codex_entry(matches[0], client, script):
            mh = matches[0]["hooks"][0]
            same_cmd = _same_handler_command(mh.get("command"), py, script, client)
            if client == "codex" and "additionalContextLimit" not in mh and same_cmd:
                if action == "status":
                    return "limited"
                if action == "enable":
                    entries[entries.index(matches[0])] = group
                    return "configured"
                if action == "disable":
                    entries.remove(matches[0])
                    if not entries:
                        del hooks[event]
                    return "absent"
            elif same_cmd and (client != "codex" or mh.get("additionalContextLimit") == 5000):
                # Same repo handoff.py under an equivalent APFS path alias (case or NFC/NFD): already configured.
                if action == "status" or action == "enable":
                    return "configured"
                if action == "disable":
                    entries.remove(matches[0])
                    if not entries:
                        del hooks[event]
                    return "absent"
            # Same repo handoff.py hook with an outdated Python interpreter path: migrate or remove safely.
            if action == "status":
                return "outdated"
            if action == "enable":
                entries[entries.index(matches[0])] = group
                return "configured"
            if action == "disable":
                entries.remove(matches[0])
                if not entries:
                    del hooks[event]
                return "absent"
        if matches and matches != [group]:
            return "conflict"
        if action == "enable" and not matches:
            entries.append(group)
            hooks[event] = entries
        if action == "disable" and matches:
            entries.remove(group)
            if not entries:
                del hooks[event]
        return "configured" if group in entries else "absent"

    group = {"enabled": True, "PreInvocation": [handler]}
    if "ai-bridge" in config and config["ai-bridge"] != group:
        if _managed_ag_entry(config["ai-bridge"], script):
            same_cmd = _same_handler_command(
                config["ai-bridge"]["PreInvocation"][0].get("command"), py, script, "antigravity"
            )
            if same_cmd:
                if action == "status" or action == "enable":
                    return "configured"
                if action == "disable":
                    config.pop("ai-bridge", None)
                    return "absent"
            if action == "status":
                return "outdated"
            if action == "enable":
                config["ai-bridge"] = group
                return "configured"
            if action == "disable":
                config.pop("ai-bridge", None)
                return "absent"
        return "conflict"
    if action == "enable":
        config["ai-bridge"] = group
    elif action == "disable":
        config.pop("ai-bridge", None)
    return "configured" if "ai-bridge" in config else "absent"


def _record_change_snapshot(snap_dir, name, previous, updated, pre_state, added_keys):
    if not snap_dir or updated is None:
        return
    folder = Path(snap_dir)
    st = folder.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o700:
        raise OSError("无效的 Hook 快照目录")
    payload = json.dumps({
        "pre_b64": None if previous[0] is None else base64.b64encode(previous[0]).decode("ascii"),
        "pre_mode": previous[1],
        "post_b64": base64.b64encode(updated).decode("ascii"),
        "pre_state": pre_state,
        "added_keys": list(added_keys),
    }, ensure_ascii=False).encode("utf-8")
    with tempfile.TemporaryDirectory(dir=folder, prefix=".snap-") as tmpdir:
        tmp = Path(tmpdir) / f"{name}.snapshot.json"
        tmp.write_bytes(payload)
        tmp.chmod(0o600)
        os.replace(tmp, folder / f"{name}.snapshot.json")


def rollback_added(home, client, added_keys, script=SCRIPT, *, python_bin=None):
    """Surgically remove only the hook keys newly added by this install, preserving legacy/concurrent entries."""
    raw_py = python_bin or HOOK_PYTHON
    resolved_py = _resolve_command_path(raw_py)
    py = os.path.abspath(resolved_py) if (resolved_py and raw_py != "/usr/bin/python3") else raw_py
    keys = [k for k in added_keys if k in (client, "codex-compact")]
    if not keys:
        return
    path = home / FILES[client]
    original = _read(path)
    raw, mode = original
    if raw is None:
        return
    config = json.loads(raw, object_pairs_hook=_object)
    if not isinstance(config, dict):
        raise ValueError("Hook 配置必须是 JSON 对象")
    changed = False
    for key in keys:
        before = _edit(config, key, "status", script, python_bin=py)
        if before == "conflict":
            raise ValueError(f"{key} 的 AI Bridge Hook 存在冲突，未改动")
        after = _edit(config, key, "disable", script, python_bin=py)
        changed |= before != after
    if changed:
        updated = (json.dumps(config, indent=2, ensure_ascii=False) + "\n").encode()
        _write(path, original, (updated, mode))


def manage(home, action, client=None, script=SCRIPT, *, python_bin=None):
    raw_py = python_bin or HOOK_PYTHON
    resolved_py = _resolve_command_path(raw_py)
    py = os.path.abspath(resolved_py) if (resolved_py and raw_py != "/usr/bin/python3") else raw_py
    if action == "enable" and (script.resolve() != script or not script.is_file()):
        raise ValueError("未找到可信的 scripts/handoff.py")
    if action == "enable" and not _is_python311(py):
        raise ValueError("未找到可信的 Python 3.11+ Hook 解释器")
    status, updates, change_meta = {}, [], []
    for name in ([client] if client else FILES):
        path = home / FILES[name]
        original = _read(path)
        raw, mode = original
        config = json.loads(raw, object_pairs_hook=_object) if raw is not None else {}
        if not isinstance(config, dict):
            raise ValueError("Hook 配置必须是 JSON 对象")
        changed = False
        pre_main_state = ""
        added_keys = []
        for key in ([name, "codex-compact"] if name == "codex" else [name]):
            before = _edit(config, key, "status", script, python_bin=py)
            if key == name:
                pre_main_state = before
            op = "status" if key == "codex-compact" and action == "enable" else action
            if op != "status" and before == "conflict":
                raise ValueError(f"{key} 的 AI Bridge Hook 存在冲突，未改动")
            after = _edit(config, key, op, script, python_bin=py)
            if key != "codex-compact" or after != "absent":
                status[key] = after
            if action == "enable" and before == "absent" and after == "configured":
                added_keys.append(key)
            changed |= before != after
        if changed:
            updated = (json.dumps(config, indent=2, ensure_ascii=False) + "\n").encode()
            updates.append((path, original, (updated, mode)))
            change_meta.append((name, original, updated, pre_main_state, added_keys))

    snap_dir = os.environ.get("AI_BRIDGE_HOOK_SNAPSHOT_DIR") if action == "enable" else None
    applied = []
    try:
        for change in updates:
            _write(*change)
            applied.append(change)
        if snap_dir:
            for name, original, updated, pre_state, added_keys in change_meta:
                _record_change_snapshot(snap_dir, name, original, updated, pre_state, added_keys)
    except BaseException:
        for path, previous, updated in reversed(applied):
            try:
                _write(path, updated, previous)
            except BaseException:
                pass
        raise
    if status.get("codex") == "configured":
        status["notice"] = "仅确认配置存在。Codex 新增或变更的 Hook 需在客户端审核并信任后生效。"
    elif status.get("codex") == "limited":
        status["notice"] = "Codex 仍使用默认输出上限。升级同步入口后请在客户端重新审核。"
    elif status.get("codex") == "outdated":
        status["notice"] = "Codex Hook 指向旧 Python 解释器路径，重新运行 install.sh 或 hooks.py enable 即可平滑迁移。"
    return status


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="按需接续 Hook，不变更客户端信任设置")
    parser.add_argument("action", choices=["status", "enable", "disable"])
    parser.add_argument("--client", choices=FILES)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        result = manage(Path.home().resolve(), args.action, args.client)
    except (OSError, ValueError, RuntimeError) as error:
        raise SystemExit(str(error))
    print(json.dumps(result, ensure_ascii=False))
