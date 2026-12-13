"""Install only the optional on-demand handoff hooks. Never grant client trust."""
import argparse
import json
import os
from pathlib import Path
from shlex import quote
import stat
import tempfile

FILES = {"codex": ".codex/hooks.json", "antigravity": ".gemini/config/hooks.json"}
SCRIPT = Path(__file__).resolve().with_name("handoff.py")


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


def _edit(config, client, action, script):
    command = f"/usr/bin/python3 -IB {quote(str(script))} {client}"
    handler = {"type": "command", "command": command, "timeout": 5}
    if client == "codex":
        group = {"hooks": [handler]}
        hooks = config.setdefault("hooks", {})
        if not isinstance(hooks, dict):
            raise ValueError("Codex hooks 格式无效")
        entries = hooks.setdefault("UserPromptSubmit", [])
        if not isinstance(entries, list):
            raise ValueError("UserPromptSubmit 格式无效")
        matches = [entry for entry in entries if "scripts/handoff.py" in json.dumps(entry)]
        if matches and matches != [group]:
            return "conflict"
        if action == "enable" and not matches:
            entries.append(group)
        if action == "disable" and matches:
            entries.remove(group)
            if not entries:
                del hooks["UserPromptSubmit"]
        return "configured" if group in entries else "absent"

    group = {"enabled": True, "PreInvocation": [handler]}
    if "ai-bridge" in config and config["ai-bridge"] != group:
        return "conflict"
    if action == "enable":
        config["ai-bridge"] = group
    elif action == "disable":
        config.pop("ai-bridge", None)
    return "configured" if "ai-bridge" in config else "absent"


def manage(home, action, client=None, script=SCRIPT):
    if action == "enable" and (script.resolve() != script or not script.is_file()):
        raise ValueError("未找到可信的 scripts/handoff.py")
    status, updates = {}, []
    for name in ([client] if client else FILES):
        path = home / FILES[name]
        original = _read(path)
        raw, mode = original
        config = json.loads(raw, object_pairs_hook=_object) if raw is not None else {}
        if not isinstance(config, dict):
            raise ValueError("Hook 配置必须是 JSON 对象")
        before = _edit(config, name, "status", script)
        if action != "status" and before == "conflict":
            raise ValueError(f"{name} 的 AI Bridge Hook 存在冲突，未改动")
        status[name] = _edit(config, name, action, script)
        if status[name] != before:
            updated = (json.dumps(config, indent=2, ensure_ascii=False) + "\n").encode()
            updates.append((path, original, (updated, mode)))

    applied = []
    try:
        for change in updates:
            _write(*change)
            applied.append(change)
    except BaseException:
        for path, previous, updated in reversed(applied):
            _write(path, updated, previous)
        raise
    if status.get("codex") == "configured":
        status["notice"] = "仅确认配置存在。Codex 新增或变更的 Hook 需在客户端审核并信任后生效。"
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
