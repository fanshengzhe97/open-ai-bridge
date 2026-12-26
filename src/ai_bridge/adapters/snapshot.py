"""Read SQLite metadata without creating a shared-memory file at the source."""
from contextlib import closing, contextmanager, ExitStack
from contextvars import ContextVar
import errno
from pathlib import Path
import shutil
import sqlite3
from stat import S_ISREG
from tempfile import TemporaryDirectory


_REQUEST = ContextVar("bridge_metadata", default=None)
_HEADERS = ContextVar("bridge_rollout_headers", default=None)
_CHECK = ContextVar("bridge_metadata_check", default=(None, False))


class IncompatibleLayout(Exception):
    """Abort a transaction before a changed routing contract can be used.

    Do not derive from ValueError or sqlite3.Error. Some readers deliberately
    treat those as unavailable optional data, which could discard old rows.
    """


@contextmanager
def check_metadata(check, *, cached=False):
    """Observe only metadata copies the requested operation actually opens."""
    token = _CHECK.set((check, cached))
    try:
        yield
    finally:
        _CHECK.reset(token)


@contextmanager
def lookup_boundary():
    """Keep unverifiable keyword hits indistinguishable from absent terms.

    A cached operation may consult a native DB only after a matching row.
    Even a failure before opening the copy must not reveal that the row exists.
    Ordinary refreshes and diagnostics keep their original errors.
    """
    try:
        yield
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        if _CHECK.get()[1]:
            raise IncompatibleLayout() from None
        raise


class _ReadOnlyCopy(sqlite3.Connection):
    """Each connection has its own SQLite state, sharing only decoded routing data."""

    routing: dict


def header_cache():
    """Only reuse headers within a single command."""
    return _HEADERS.get()


@contextmanager
def metadata_request():
    """Hold private copies only until this CLI command or individual tool call returns."""
    with ExitStack() as cleanup:
        token = _REQUEST.set(({}, cleanup))
        headers = _HEADERS.set({})
        try:
            yield
        finally:
            _HEADERS.reset(headers)
            _REQUEST.reset(token)


def _snapshot(files: tuple[Path, Path]) -> dict[Path, tuple]:
    state = {}
    for path in files:
        try:
            stat = path.lstat()
        except FileNotFoundError:
            continue
        if not S_ISREG(stat.st_mode):
            raise OSError("Expected a regular database file")
        # Include SQLite header (file change counter at 24..28, schema cookie at 40..44)
        # and WAL header/tail so rapid same-size updates within one filesystem timestamp tick
        # still invalidate the in-request snapshot cache.
        try:
            with path.open("rb") as fh:
                head = fh.read(100)
                if path.name.endswith("-wal") and stat.st_size > 100:
                    fh.seek(max(100, stat.st_size - 64))
                    head += fh.read(64)
        except FileNotFoundError:
            continue
        state[path] = stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, head
    return state


def metadata_version(main: Path):
    """Compare the source DB and WAL across an operation on a separate log."""
    if main.resolve() != main:
        raise OSError("Metadata path changed")
    return _snapshot((main, main.with_name(main.name + "-wal")))


def _copy_files(version, cleanup):
    """Keep the DB, WAL and SQLite scratch space on one private volume."""
    for base in (None, Path.home()):
        try:
            with ExitStack() as attempt:
                folder = Path(attempt.enter_context(TemporaryDirectory(dir=base, prefix=".ai-bridge-")))
                # Leave room for SQLite to build the WAL index on the copy.
                if shutil.disk_usage(folder).free < sum(v[2] for v in version.values()) + 1024**2:
                    raise OSError(errno.ENOSPC, "snapshot")
                for path in version:
                    shutil.copyfile(path, folder / path.name)
                cleanup.enter_context(attempt.pop_all())
                return folder
        except OSError as error:
            if error.errno not in (errno.ENOSPC, errno.EDQUOT):
                raise
            if base is not None:
                raise ValueError("临时空间不足，无法核验会话") from None


@contextmanager
def metadata_copy(main: Path):
    with lookup_boundary(), ExitStack() as local:
        copies, cleanup = _REQUEST.get() or ({}, local)
        # The desktop can publish a tool result and the parent state in quick
        # succession. Keep at most one in-flight copy even during that burst.
        for _ in range(3):
            before = metadata_version(main)
            if main not in before:
                copies.pop(main, None)
                yield None
                return
            version, target, routing = copies.get(main, (None, None, None))
            if before != version:
                with ExitStack() as trial:
                    directory = _copy_files(before, trial)
                    if before != metadata_version(main):
                        continue
                    cleanup.enter_context(trial.pop_all())
                target = directory / main.name
                routing = {}
                copies[main] = before, target, routing
            # Each consumer gets its own read-only connection, row factory
            # and authorizer. A WAL reader can create SHM only in our copy.
            with closing(sqlite3.connect(target.as_uri() + "?mode=ro", uri=True, factory=_ReadOnlyCopy)) as db:
                db.routing = routing
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("PRAGMA query_only=ON")
                if check := _CHECK.get()[0]:
                    check(main, db)
                yield db
                return
        raise OSError("Native metadata changed during copy")
