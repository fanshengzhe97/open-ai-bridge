"""Install, migrate or remove only AI Bridge's two WSL skill entries."""
import argparse
import json
import os
from pathlib import Path
import sys
import tempfile


REPO = Path(__file__).resolve().parents[1]
SKILL = REPO / "skills/ai-bridge/SKILL.md"
if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(REPO / "src"))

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
            if entry.is_symlink() and entry.readlink() == source.parent:
                entry.unlink()
            if not entry.is_symlink() and not entry.exists():
                saved.rename(entry)
            raise
        _remove("codex", saved, source)
    finally:
        # A concurrent change must never cause deletion of an unknown file.
        if not any(staging.iterdir()):
            staging.rmdir()


def manage(home: Path, action: str, source=SKILL):
    """No overwrites. Upgrade only an exact old file link with no sibling files."""
    home = home.resolve(strict=True)
    if action not in ("status", "enable", "disable"):
        raise ValueError("操作不支持")
    targets = {client: home / rel / "ai-bridge" for client, rel in ROOTS.items()}
    status = {c: entry_state(c, entry, source) for c, entry in targets.items()}
    if action == "status":
        return status
    if action == "enable":
        if not valid_source(source):
            raise ValueError("技能源文件不可用或源目录含有其他文件")
        if any(state in ("conflict", "broken") for state in status.values()):
            raise ValueError("已有同名目录或路径含非预期链接，未改动")
        created = []
        try:
            for client, entry in targets.items():
                if status[client] != "absent":
                    continue
                _create(client, entry, source)
                created.append((client, entry))
                if entry_state(client, entry, source) != "enabled" or not (entry / "SKILL.md").samefile(source):
                    raise ValueError("技能入口验证失败")
            if status["codex"] == "legacy":
                _upgrade(targets["codex"], source)
        except BaseException:
            for client, entry in reversed(created):
                _remove(client, entry, source)
            raise
    else:
        for client, entry in targets.items():
            _remove(client, entry, source)
    return manage(home, "status", source)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="管理两个 WSL 用户级 AI Bridge 技能入口")
    parser.add_argument("action", choices=["status", "enable", "disable"])
    action = parser.parse_args().action
    os.umask(0o077)
    try:
        if action == "enable" and not os.access(REPO / "ai-bridge", os.X_OK):
            raise ValueError("缺少可执行的 ai-bridge 入口，请检查源码和执行权限")
        print(json.dumps(manage(Path.home(), action)))
    except (OSError, ValueError, RuntimeError) as error:
        raise SystemExit(str(error))
