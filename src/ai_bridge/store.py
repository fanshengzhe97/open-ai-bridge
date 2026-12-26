"""Shared checks and transactions for private AI Bridge databases."""
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
from stat import S_IMODE, S_ISREG

from .scope import private_dir


def json_line(result):
    """Use the same single-line representation for byte limits and CLI output."""
    line = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    for char in "\x85\u2028\u2029":
        line = line.replace(char, "\\u%04x" % ord(char))
    return line


def _present(path: Path) -> bool:
    try:
        st = path.lstat()
    except FileNotFoundError:
        return False
    if (not S_ISREG(st.st_mode) or st.st_uid != os.getuid()
            or S_IMODE(st.st_mode) != 0o600 or st.st_nlink != 1):
        raise ValueError("私有文件须为当前用户独占的 0600 普通文件，不能是链接")
    return True


def database_present(path: Path) -> bool:
    """Validate the main file and SQLite sidecars using metadata only."""
    # Check all three before connecting. SQLite may open or remove a journal
    # even when the caller has not issued a write yet.
    sidecars = [_present(path.with_name(path.name + ext)) for ext in ("-journal", "-wal", "-shm")]
    if _present(path):
        return True
    if any(sidecars):
        raise ValueError("数据库主文件缺失，请保留附属文件并核对备份")
    return False


def _prepare(path: Path, create: bool) -> bool:
    if private_dir(path.parent, create=create) is None:
        return False
    if database_present(path):
        return True
    if not create:
        return False
    try:
        path.touch(mode=0o600, exist_ok=False)
    except FileExistsError:
        pass  # A concurrent first writer may have created the file.
    if not _present(path):
        raise ValueError("建库时文件发生变化，请检查状态目录后重试")
    return True


@contextmanager
def database(path: Path, *, write=False, create=False, timeout=5):
    if not _prepare(path, create):
        yield None
        return
    uri = path.as_uri() + ("?mode=rw" if write else "?mode=ro")
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=timeout, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA temp_store=MEMORY")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
    except sqlite3.Error as error:
        name = "索引"
        code = getattr(error, "sqlite_errorcode", 0) & 0xff
        if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise ValueError(f"{name}正忙，请稍后重试") from error
        if code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
            raise ValueError(f"{name}损坏或格式不符，请保留原文件并核对备份") from error
        raise ValueError(f"{name}读写失败，请检查文件格式、权限和可用空间") from error


def initialized(db, schema: str, *, version=0) -> bool:
    """Recognize an empty first transaction without adopting an unrelated DB."""
    actual = db.execute("PRAGMA user_version").fetchone()[0]
    rows = db.execute("SELECT type, sql FROM sqlite_schema WHERE type != 'index'").fetchall()
    if (not rows and not actual and not db.execute("PRAGMA schema_version").fetchone()[0]
            and not db.execute("PRAGMA application_id").fetchone()[0]):
        return False
    if actual != version:
        raise ValueError("本地数据库版本不兼容，请保留原文件并核对版本")
    # Check only the schema, never the transcript or inbox contents. FTS5
    # creates additional shadow tables. Views and triggers are not used here.
    expected = {" ".join(stmt.split()) for stmt in schema.split(";") if stmt.strip()}
    found = {" ".join(sql.split()) for kind, sql in rows if kind == "table" and sql}
    if not expected <= found or any(kind != "table" for kind, _ in rows):
        raise ValueError("本地数据库结构不符，请保留原文件并核对备份")
    return True


def read_private(path, *, limit=256*1024):
    """Refuse symlinks, shared files and accidentally world-readable state."""
    if private_dir(path.parent, create=False) is None or not _present(path):
        return None
    if path.stat().st_size > limit:
        raise ValueError("私有文件过大，未加载")
    return path.read_bytes()


def atomic_write(path, body, previous, *, limit=256*1024):
    """Call under the registry lock. Never replace an unseen external edit."""
    from tempfile import NamedTemporaryFile
    if limit is not None and len(body) > limit:
        raise ValueError("私有文件过大，未写入")
    private_dir(path.parent)
    with NamedTemporaryFile(dir=path.parent, delete=False) as file:
        tmp = Path(file.name)
        try:
            file.write(body)
            file.flush()
            os.fsync(file.fileno())
            if read_private(path) != previous:
                raise ValueError("文件已更新，请重新读取后再提交")
            if previous is None:
                os.link(tmp, path)
                tmp.unlink()
            else:
                os.replace(tmp, path)
            fd = os.open(path.parent, os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            tmp.unlink(missing_ok=True)
