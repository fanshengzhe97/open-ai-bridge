"""Explicit project boundaries. No implicit import of every conversation."""
from collections.abc import Iterator
from contextlib import contextmanager
import fcntl
from functools import cached_property
import hashlib
import json
import os
import re
import sys
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path
from stat import S_IMODE, S_ISDIR, S_ISREG
from urllib.parse import unquote, urlsplit

from .adapters import antigravity, codex
from .model import Source
from .path_identity import (
    matched_root_depth,
    root_matches,
    same_alias_path,
    same_existing_path,
    same_or_inside_path,
    same_target_path,
)

READERS = {"codex": codex, "antigravity": antigravity}
HOSTS = ("wsl", "windows")
CLIENT_DIRS = (".codex", ".gemini", ".agents", ".antigravity-server")


def _has_client_dir(parts) -> bool:
    if sys.platform == "darwin":
        return any(p.casefold() in CLIENT_DIRS for p in parts)
    return any(d in parts for d in CLIENT_DIRS)


def canonical(value: str) -> str:
    """Match drive paths, WSL mounts and local file URIs, never fuzzy prefixes."""
    if not isinstance(value, str) or not value or "\x00" in value:
        return ""
    if value.startswith("file:"):
        try:
            u = urlsplit(value)
            if u.netloc not in ("localhost", "") or u.query or u.fragment:
                return ""
            value = unquote(u.path, errors="strict")
        except ValueError:
            return ""
    if value.startswith("/") and chr(92) in value:
        return ""
    val = value.replace("\\", "/")
    if val.startswith("//") or ".." in val.split("/") or "\x00" in val:
        return ""
    drive = re.match(r"^/?([a-zA-Z]):/(.*)", val)
    if drive:
        val = f"/mnt/{drive[1].lower()}/{drive[2]}"
    if not val.startswith("/"):
        return ""
    val = os.path.normpath(val)
    if re.match(r"^/mnt/\w(/|$)", val):
        val = val.casefold()
    return val


def _broad(path, homes):
    if not path or path in {"/", "/home", "/mnt"} or path in homes:
        return True
    if sys.platform == "darwin":
        low = path.casefold()
        if (low in {"/users", "/system/volumes/data/home", "/system/volumes/data/users"}
                or re.fullmatch(r"/(?:system/volumes/data/)?users/[^/]+", low)):
            return True
        p = Path(path)
        if p.exists() and any(same_existing_path(p, Path(h)) for h in homes if h):
            return True
    return bool(re.fullmatch(r"/home/[^/]+|/mnt/[a-z](?:/users(?:/[^/]+)?)?", path))


def _pointer(file, prefix=""):
    """Read one small Git path marker. Never load repository config or invoke Git."""
    info = file.lstat()
    if not S_ISREG(info.st_mode) or info.st_size > 4096 or file.resolve() != file:
        return None
    raw = file.read_text(encoding="utf-8").rstrip("\n")
    if not raw.startswith(prefix) or not raw[len(prefix):] or "\n" in raw:
        return None
    return (file.parent / raw[len(prefix):]).resolve(strict=True)


def _same_repo(a: Path | None, b: Path | None) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return a == b or (sys.platform == "darwin" and same_existing_path(a, b))


def _repository(folder):
    """Require a linked checkout and its common administrative directory to name each other."""
    for directory in (folder, *folder.parents):
        mark = directory / ".git"
        if not os.path.lexists(mark):
            continue
        if mark.is_dir() and not mark.is_symlink():
            common = mark
        else:
            admin = _pointer(mark, "gitdir: ")
            if not admin or admin.parent.name != "worktrees":
                return None
            common = admin.parent.parent
            if not (_same_repo(_pointer(admin / "commondir"), common)
                    and _same_repo(_pointer(admin / "gitdir"), mark)):
                return None
        if (common / "HEAD").is_file() and (common / "objects").is_dir():
            return common
        return None
    return None


def absolute(v: str) -> Path:
    if not isinstance(v, str) or not Path(v).expanduser().is_absolute():
        raise ValueError("必须使用绝对路径或 ~/ 路径")
    return Path(v).expanduser().resolve()


def key(src: Source) -> str:
    return f"{src.provider}@{src.host}:{src.session}"


def private_dir(path: Path, *, create=True) -> Path | None:
    if path.resolve() != path or path.is_symlink():
        raise ValueError("状态目录不能是符号链接")
    try:
        st = path.lstat()
    except FileNotFoundError:
        if not create:
            return None
        parent = next(p for p in path.parents if p.exists())
        if not parent.is_dir() or parent.stat().st_mode & 0o022:
            raise ValueError("状态目录上级路径不安全，请使用 WSL 私有目录")
        # mkdir(parents=True) would create intermediate levels with the
        # caller's default permissions instead of the requested private mode.
        for part in path.relative_to(parent).parts:
            parent /= part
            parent.mkdir(mode=0o700, exist_ok=True)
        st = path.lstat()
    if not S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or S_IMODE(st.st_mode) != 0o700:
        raise ValueError("状态目录须由当前用户拥有，权限须为 0700，请使用 WSL 私有目录")
    return path


@dataclass(frozen=True)
class Project:
    name: str
    directory: Path
    homes: dict[str, Path]
    roots: frozenset[str]
    selected: frozenset[str]
    docs: tuple[Source, ...]
    policy: str
    no_project: bool = False
    # Reserved by other registered projects.
    excluded: frozenset[str] = field(default=frozenset(), compare=False)
    foreign_roots: frozenset[str] = field(default=frozenset(), compare=False)
    verified_docs: frozenset[str] = frozenset()
    verified_sessions: frozenset[str] = frozenset()
    bookmarks: frozenset[str] = frozenset()
    other_bookmarks: frozenset[str] = field(default=frozenset(), compare=False)

    @cached_property
    def bookmarked(self):
        return frozenset(ref.partition("/")[0] for ref in self.bookmarks)

    def limited(self, identity):
        return identity in self.other_bookmarks or identity in self.bookmarked

    @cached_property
    def route_policy(self):
        # Nested projects change the per-turn route without changing the profile on disk.
        nested = sorted(r for r in self.foreign_roots if any(same_or_inside_path(r, p) for p in self.roots))
        return hashlib.sha256(json.dumps([self.policy, nested]).encode()).hexdigest() if nested else self.policy

    @property
    def index_policy(self):
        # A single-message grant changes only the search cache.
        if not self.bookmarks:
            return self.route_policy
        manifest = json.dumps([self.route_policy, sorted(self.bookmarks), sorted(self.foreign_roots)]).encode()
        return self.route_policy + ":bookmarks:" + hashlib.sha256(manifest).hexdigest()

    @classmethod
    def load(cls, path: Path):
        return cls.parse(path.read_text(encoding="utf-8"))

    @classmethod
    def parse(cls, text: str):
        raw = tomllib.loads(text)
        bookmarks = raw.pop("bookmarks", [])
        # Recognize the old option without activating legacy sharing.
        share_replies = raw.pop("share_replies", False)
        if type(share_replies) is not bool:
            raise ValueError("单轮回传开关 share_replies 须为布尔值")
        allowed = {"version", "project", "state_dir", "homes", "roots", "include", "documents",
                   "verified_sessions", "no_project"}
        if type(raw.get("version")) is not int or raw["version"] != 1 or raw.keys() - allowed:
            raise ValueError("不支持的配置字段或格式版本")
        name = raw.get("project", "")
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,62}", name):
            raise ValueError("project 必须是简短的项目标识")
        locations = raw.get("homes")
        if not isinstance(locations, dict) or not locations or locations.keys() - set(HOSTS):
            raise ValueError("请显式指定 homes.wsl 或 homes.windows")
        homes = {k: absolute(v) for k, v in locations.items()}
        state = absolute(raw.get("state_dir", ""))
        lexical = Path(raw["state_dir"]).expanduser()
        if state != lexical:
            raise ValueError("状态目录及其上级路径不能包含符号链接或上级跳转")
        if same_or_inside_path(state / name, Path(__file__).resolve().parents[2], follow_symlinks=True):
            raise ValueError("项目状态必须保存在程序源码目录外")
        native = [(base / d).resolve() for base in {*homes.values(), Path.home()} for d in CLIENT_DIRS]
        if (_has_client_dir(state.parts) or _has_client_dir(lexical.parts)
                or any(same_or_inside_path(state / name, path, follow_symlinks=True) for path in native)):
            raise ValueError("状态目录不能位于原生客户端内")
        roots, include = raw.get("roots", []), raw.get("include", [])
        verified = raw.get("verified_sessions", [])
        if not all(isinstance(l, list) and all(isinstance(v, str) for v in l)
                   for l in (roots, include, verified)):
            raise ValueError("roots / include / verified_sessions 必须是字符串数组")
        if set(include).intersection(verified) or len(set(verified)) != len(verified):
            raise ValueError("同一会话不能重复登记")
        include = include + verified
        roots = frozenset(map(canonical, roots))
        forbidden = {canonical(str(h)) for h in [*homes.values(), Path.home()]}
        if any(_broad(x, forbidden) for x in roots):
            raise ValueError("不能按主目录、磁盘根目录或未知路径批量授权，请逐条使用 include")
        for value in include:
            m = re.fullmatch(r"(codex|antigravity)@(wsl|windows):[a-zA-Z0-9_.-]+", value)
            if not m or m[2] not in homes or value.partition(":")[2] in (".", ".."):
                raise ValueError("include 格式为 codex@wsl:会话ID 或 antigravity@windows:会话ID")
        if (not isinstance(bookmarks, list) or len(bookmarks) > 256
                or not all(isinstance(ref, str) for ref in bookmarks) or (bookmarks and not roots)):
            raise ValueError("消息书签须有项目根目录，每个项目最多登记 256 条")
        positions = set()
        for ref in bookmarks:
            match = re.fullmatch(
                r"antigravity@(wsl|windows):([A-Za-z0-9_.-]{1,160})/(0|[1-9a-f][0-9a-f]{0,14})\.[0-9a-f]{32}",
                ref)
            loc = ref.rpartition(".")[0]
            if (not match or match[1] not in homes or match[2] in (".", "..")
                    or ref.partition("/")[0] in include or loc in positions):
                raise ValueError("消息书签格式错误、位置重复或与整段授权冲突")
            positions.add(loc)
        docs = []
        verified_docs = set()
        documents = raw.get("documents", [])
        if not isinstance(documents, list):
            raise ValueError("documents 必须是文档数组")
        for item in documents:
            if not isinstance(item, dict) or item.keys() - {"require_summary"} != {"provider", "host", "path"}:
                raise ValueError("documents 需要 provider、host 和 path")
            provider, host, rel = item["provider"], item["host"], item["path"]
            if "require_summary" in item and (item["require_summary"] is not True or provider != "antigravity"):
                raise ValueError("仅 Brain 文档可要求核对会话摘要")
            if (not all(isinstance(v, str) for v in (host, provider, rel))
                    or host not in homes or provider not in READERS or "\x00" in rel):
                raise ValueError("文档来源不合法")
            if provider == "antigravity":
                prefixes = (".gemini/antigravity/brain/",)
            else:
                prefixes = (".codex/memories/", ".codex/memories_v2/")
            if (not rel.startswith(prefixes) or Path(rel).suffix != ".md"
                    or ".." in Path(rel).parts or ".git" in Path(rel).parts):
                raise ValueError("只允许逐文件选择 Brain 或 Codex 记忆目录内的 Markdown")
            file = homes[host] / rel
            sid = "doc-" + hashlib.sha256(rel.encode()).hexdigest()[:24]
            docs.append(Source(provider, host, sid, file))
            if item.get("require_summary"):
                verified_docs.add(key(docs[-1]))
        no_project = raw.get("no_project", False)
        if type(no_project) is not bool or (no_project and roots):
            raise ValueError("no_project 须为布尔值，启用时禁止登记目录")
        if not roots and not include and not docs and not no_project:
            raise ValueError("未设置任何可共享来源，默认拒绝")
        resolved = {k: str(v) for k, v in homes.items()}
        policy = hashlib.sha256(json.dumps({**raw, "homes": resolved}, sort_keys=True).encode()).hexdigest()
        return cls(name, state / name, homes, roots, frozenset(include), tuple(docs), policy,
                   verified_docs=frozenset(verified_docs),
                   verified_sessions=frozenset(verified), bookmarks=frozenset(bookmarks), no_project=no_project)

    def owns_root(self, workspace: str) -> bool:
        path = canonical(workspace)
        return bool(path) and root_matches(path, self.roots, follow_symlinks=False)

    def inside_root(self, path: str) -> bool:
        norm = canonical(path)
        return bool(norm) and any(same_or_inside_path(norm, root, follow_symlinks=False) for root in self.roots)

    def conflicts(self, workspace: str) -> bool:
        if not workspace:
            return False
        path = canonical(workspace)
        if not path:
            return True
        if not self.foreign_roots:
            return False

        # The nearest registered ancestor owns the boundary. This only limits
        # manual selections. It never grants access to a descendant directory.
        def nearest(roots):
            return max((matched_root_depth(path, root, follow_symlinks=True) for root in roots), default=0)

        foreign = nearest(self.foreign_roots)
        return foreign > 0 and foreign >= nearest(self.roots)

    @cached_property
    def _homes(self):
        return {canonical(str(h)) for h in [*self.homes.values(), Path.home()]}

    def permits_context(self, original: str, cwd: str) -> bool:
        """Follow a selected chat, never grant other chats based on directory proximity."""
        cwd = canonical(cwd)
        if not cwd or self.conflicts(cwd):
            return False
        base = canonical(original)
        if root_matches(cwd, self.roots, follow_symlinks=False) or (
            base and (cwd == base or same_alias_path(Path(cwd), Path(base)))
        ):
            return True
        if _broad(cwd, self._homes):
            return False
        try:
            path = Path(cwd)
            if canonical(str(path.resolve())) != cwd:
                return False
            # Explicit project roots can cover historical folders no longer present.
            if any(same_or_inside_path(cwd, root, follow_symlinks=False) for root in self.roots):
                return True
            if not path.is_dir() or ".git" in path.parts:
                return False
            anchors = self.roots
            if not _broad(base, self._homes) and not self.conflicts(base):
                anchors = anchors | {base}
            if not anchors:
                return False
            repo = _repository(path)
            for anchor in anchors:
                origin = Path(anchor)
                if not origin.is_dir() or origin.resolve() != origin:
                    continue
                # A chat-only binding may use a real child directory, but a
                # checkout nested inside it is a separate project.
                if (same_or_inside_path(path, origin, follow_symlinks=False) or repo) and _same_repo(_repository(origin), repo):
                    return True
        except (OSError, RuntimeError, ValueError):
            return False
        return False

    def accepts(self, s: Source) -> bool:
        identity = key(s)
        if (s.desktop_created or identity in self.excluded or self.limited(identity)
                or (s.parent and (self.roots or identity in self.verified_sessions))):
            return False
        if (s.provider == "codex" and not s.workspace
                and (self.foreign_roots or identity in self.verified_sessions)):
            return False
        if identity in self.selected:
            return not self.conflicts(s.workspace)
        return not s.parent and self.owns_root(s.workspace)

    def checks_ag_summary(self, host: str) -> bool:
        # Manually declared offline archives can lack summaries. A verified
        # grant must never turn into an archive grant when the DB vanishes.
        return bool(self.foreign_roots or any(s.startswith(f"antigravity@{host}:")
                                              for s in self.verified_sessions))

    def ag_sources(self, host: str) -> Iterator[Source]:
        home = self.homes[host]
        sessions = None
        if not self.roots:
            sessions = [choice.split(":", 1)[1] for choice in sorted(self.selected - self.excluded)
                        if choice.startswith(f"antigravity@{host}:")]
        if sessions is not None and not self.checks_ag_summary(host):
            for sid in sessions:
                src = antigravity.selected(home, host, sid)
                if src:
                    yield src
            return
        # Even an ID-only profile must consult current metadata when another
        # registered workspace can conflict with a previously approved pin.
        conflicts = self.conflicts if self.checks_ag_summary(host) else None
        yield from antigravity.discover(home, host, strict=True, accept=self.accepts,
                                        conflicts=conflicts, sessions=sessions)

    def sources(self, only=""):
        for host, home in self.homes.items():
            if not self.roots:
                providers = {only} if only else READERS.keys()
                if (not any(s.startswith(f"{p}@{host}:") for p in providers for s in self.selected)
                        and not any(d.host == host and d.provider in providers for d in self.docs)):
                    continue
            if not home.is_dir():
                raise ValueError(f"{host} 路径不可用，停止刷新")
            for provider, reader in READERS.items():
                if only and provider != only:
                    continue
                if not self.roots and not any(
                    item.startswith(f"{provider}@{host}:") for item in self.selected
                ):
                    continue
                if provider == "antigravity":
                    yield from self.ag_sources(host)
                    continue
                for s in reader.discover(home, host, accept=self.accepts):
                    if self.accepts(s):
                        yield s
        yield from self.documents(only)

    def documents(self, only=""):
        if self.docs:
            from .documents import permitted
            cache = {}
            for source in self.docs:
                if only and source.provider != only:
                    continue
                if not self.homes[source.host].is_dir():
                    raise ValueError("文档所在用户目录不可用，停止刷新")
                if permitted(self, source, cache):
                    yield source


def profiles(repository: Path) -> Iterator[tuple[Path, Project]]:
    """Only the owner-managed registry, never a TOML from an arbitrary checkout."""
    repository = repository.resolve(strict=True)
    if (not repository.is_dir() or repository.stat().st_uid != os.getuid()
            or repository.stat().st_mode & 0o022):
        raise ValueError("工具目录需由当前用户管理且不可由其他用户写入")
    managed = repository == home() / "config"
    for profile in sorted(repository.glob("*.local.toml")):
        st = profile.lstat()
        if (profile.is_symlink() or not profile.is_file() or st.st_nlink != 1
                or st.st_uid != os.getuid() or st.st_mode & 0o022):
            raise ValueError("项目配置路径或权限不安全")
        project = Project.load(profile)
        if managed and project.directory != repository.parent / "data" / project.name:
            raise ValueError("请将登记项目的 state_dir 指向当前数据目录下的 data 子目录")
        yield profile, project


@contextmanager
def registry_lock(repository: Path, *, write=False):
    """Order config changes after any in-flight operation using the old scope."""
    fd = os.open(repository, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        yield fd
    finally:
        os.close(fd)


def _resolve(registered, matches):
    if len(matches) != 1:
        raise ValueError("当前目录未登记或匹配多个项目，不会退回到其他项目")
    project = matches[0]
    reserved = set()
    reserved_paths = set()
    foreign_roots = set()
    foreign_bookmarks, foreign_locations = set(), set()
    for other in registered:
        if other is project:
            continue
        if other.name.casefold() == project.name.casefold():
            raise ValueError("存在重名项目")
        if other.directory == project.directory or (
            sys.platform == "darwin" and same_target_path(other.directory, project.directory)
        ):
            raise ValueError("多个项目共用同一个状态目录，已停止以免覆盖索引")
        reserved.update(other.selected)
        foreign_bookmarks.update(other.bookmarked)
        foreign_locations.update(ref.rpartition(".")[0] for ref in other.bookmarks)
        reserved_paths.update(canonical(str(doc.path)) for doc in other.docs)
        foreign_roots.update(other.roots)
    if project.selected & reserved:
        raise ValueError("同一会话已被多个项目明确关联，请先核对配置")
    if (project.selected & foreign_bookmarks or project.bookmarked & reserved
            or any(ref.rpartition(".")[0] in foreign_locations for ref in project.bookmarks)):
        raise ValueError("不同项目不能共享同一条消息或混用整段会话授权")
    if (project.roots & foreign_roots
            or (sys.platform == "darwin" and any(
                same_target_path(Path(r1), Path(r2)) for r1 in project.roots for r2 in foreign_roots
            ))):
        raise ValueError("同一工作区已登记到多个项目，请先核对配置")
    reserved.update(
        key(doc) for doc in project.docs
        if root_matches(canonical(str(doc.path)), reserved_paths, follow_symlinks=True)
    )
    return replace(project, excluded=frozenset(reserved), foreign_roots=frozenset(foreign_roots),
                   other_bookmarks=frozenset(foreign_bookmarks))


def workspace_matches(projects, cwd):
    """Prefer an exact or nearest registered root, then an unambiguous linked checkout."""
    exact = [p for p in projects if p.owns_root(cwd)]
    if exact:
        return exact
    roots = [root for p in projects for root in p.roots if same_or_inside_path(cwd, root, follow_symlinks=False)]
    if roots:
        nearest = max(roots, key=lambda r: matched_root_depth(cwd, r, follow_symlinks=False))
        return [p for p in projects if p.owns_root(nearest) and p.permits_context("", cwd)]
    return [p for p in projects if p.roots and p.permits_context("", cwd)]


def here(repository: Path, cwd: Path) -> Project:
    root = canonical(str(cwd.resolve(strict=True)))
    registered = [project for _, project in profiles(repository)]
    matches = workspace_matches(registered, root)
    if not matches:
        raise ValueError("当前目录未登记，使用 -p 明确指定项目或先绑定会话")
    return _resolve(registered, matches)


def named(repository: Path, path: Path) -> Project:
    entries = list(profiles(repository))
    return _resolve([p for _, p in entries], [p for label, p in entries if label == path])


def home():
    base = Path(os.environ.get("AI_BRIDGE_HOME") or "~/.ai-shared").expanduser()
    if not base.is_absolute() or base.resolve() != base:
        raise ValueError("请指定无链接的绝对数据目录")
    if (same_or_inside_path(base, Path(__file__).resolve().parents[2], follow_symlinks=True)
            or _has_client_dir(base.parts)):
        raise ValueError("数据目录应放在程序和原生客户端目录以外")
    return base
