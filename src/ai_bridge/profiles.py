"""Preview and explicitly register local workspace profiles, without scanning history."""
from dataclasses import replace
import json
import os
from pathlib import Path
import stat

from . import binding, scope, store
from .adapters import antigravity


def configure(command_parser):
    commands = command_parser.add_subparsers(dest="project_action", required=True)
    commands.add_parser("list", help="只列已登记的工作区，不扫描日志")
    add = commands.add_parser("add", allow_abbrev=False, help="预览登记当前工作区，加 --apply 才写入")
    add.add_argument("name", help="项目名，使用英文字母、数字、点、连字符或下划线")
    add.add_argument("--root", type=Path, action="append", default=[], help="另一个工作区目录，可重复")
    add.add_argument("--include", action="append", default=[], help="额外授权的完整会话 ID，可重复")
    add.add_argument("--windows-home", type=Path, help="Windows 用户目录在 WSL 中的挂载路径")
    add.add_argument("--apply", action="store_true", help="创建新配置，不覆盖已有项目")
    return commands


def _directory(path: Path, cwd: Path) -> Path:
    path = (cwd / path.expanduser()).resolve(strict=True)
    if not path.is_dir():
        raise ValueError("工作区和用户目录必须是已存在的目录")
    return path


def _draft(args, repository, cwd):
    roots = [str(_directory(path, cwd)) for path in [Path("."), *args.root]]
    homes = {"wsl": str(Path.home().resolve(strict=True))}
    if args.windows_home:
        windows = _directory(args.windows_home, cwd)
        if str(windows) == homes["wsl"]:
            raise ValueError("两个客户端数据目录不能是同一用户目录")
        homes["windows"] = str(windows)
    # Strings and string arrays use JSON escaping, also valid in TOML basic strings.
    fields = {"version": 1, "project": args.name, "state_dir": str(repository.parent / "data"),
              "roots": roots, "include": args.include}
    lines = []
    for section, items in [("", fields), ("[homes]", homes)]:
        if section:
            lines.extend(("", section))
        for key, value in items.items():
            literal = json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")
            lines.append(f"{key} = {literal}")
    text = "\n".join(lines) + "\n"
    project = scope.Project.parse(text)
    if len(project.roots) != len(roots) or len(project.selected) != len(args.include):
        raise ValueError("请去掉重复的工作区或会话 ID")
    if any(item.rsplit(":", 1)[-1] in {".", ".."} for item in project.selected):
        raise ValueError("会话 ID 不合法")
    return project, text


def _check_state_parents(repository):
    for parent in (repository.parent / "data",):
        try:
            st = parent.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o022:
            raise ValueError("状态目录路径不安全")


def _check(project, target, existing):
    for path, other in existing:
        if (other.name.casefold() == project.name.casefold()
                or path.name.casefold() == target.name.casefold()):
            raise ValueError("项目名或配置文件已存在，不会覆盖")
        if project.roots & other.roots:
            raise ValueError("工作区已登记到其他项目")
        if project.selected & (other.selected | other.bookmarked):
            raise ValueError("会话 ID 已登记到其他项目")
        if (project.directory.is_relative_to(other.directory)
                or other.directory.is_relative_to(project.directory)):
            raise ValueError("项目状态目录与其他项目重叠")
    if project.selected:
        binding.check_other_bindings(existing, project.name, project.selected)
    # Project.parse resolves paths. Check lexical parents as well, including broken links.
    _check_state_parents(target.parent)
    if os.path.lexists(target) or os.path.lexists(project.directory):
        raise ValueError("已存在同名文件或状态目录，不会覆盖或接管")
    # Check both orders of registration for explicit pins and workspace matches.
    if existing:
        _overlap(project, set().union(*(other.roots for _, other in existing)))
        for _, other in existing:
            _overlap(other, project.roots)


def _overlap(project, foreign_roots):
    if not project.selected or not foreign_roots:
        return

    conflicts = replace(project, foreign_roots=frozenset(foreign_roots)).conflicts
    conflict = "显式选择的会话与另一项目的工作区冲突，未登记"
    for host, home in project.homes.items():
        for provider, adapter in scope.READERS.items():
            ids = {item.split(":", 1)[1] for item in project.selected
                   if item.startswith(f"{provider}@{host}:")}
            if not ids:
                continue
            if provider == "antigravity":
                root = home / ".gemini/antigravity"
                if root.resolve() != root:
                    raise ValueError("不读取链接指向的会话目录")
                workspaces, parents = antigravity._metadata(root, strict=True)
                for sid in ids & workspaces.keys():
                    if antigravity._lineage(sid, workspaces, parents, conflicts=conflicts) is None:
                        raise ValueError(conflict)
                continue
            rows = adapter.discover(home, host, accept=lambda s: s.session in ids)
            for source in rows:
                if source.session in ids and conflicts(source.workspace):
                    raise ValueError(conflict)


def _summary(path, project):
    return {"project": project.name, "profile": path.name, "roots": sorted(project.roots),
            "hosts": sorted(project.homes), "included_ids": len(project.selected),
            "documents": len(project.docs), "bookmarks": len(project.bookmarks)}


def run(args, repository: Path, cwd: Path) -> dict:
    if getattr(args, "config", None) or getattr(args, "here", False):
        raise ValueError("管理项目时请勿同时指定 --here 或 -c")
    repository = repository.resolve(strict=True)
    apply = args.project_action == "add" and args.apply
    with scope.registry_lock(repository, write=apply):
        existing = list(scope.profiles(repository))
        if args.project_action == "list":
            return {"projects": [_summary(path, project) for path, project in existing]}
        project, text = _draft(args, repository, cwd)
        target = repository / f"{project.name}.local.toml"
        _check(project, target, existing)
        if apply:
            store.atomic_write(target, text.encode(), None)
        return {**_summary(target, project), "applied": apply, "include": sorted(project.selected),
                "homes": {k: str(p) for k, p in project.homes.items()},
                "state": str(project.directory)}
