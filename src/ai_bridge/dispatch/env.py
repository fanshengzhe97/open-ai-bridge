"""Isolated CODEX_HOME management, mandatory auth.json scrub, blind snapshots, and rollout auditing."""
from __future__ import annotations

import glob
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import tomllib
from typing import Any, Sequence

from .compute import END as COMPUTE_END, HEADER as COMPUTE_HEADER, START as COMPUTE_START

DEFAULT_REAL_AUTH = Path.home() / ".codex" / "auth.json"
_FORBIDDEN_EXTRA_TOML_KEYS = frozenset({
    "model", "model_reasoning_effort", "web_search", "agents", "features", "developer_instructions",
})
_VALID_CODEX_WEB_SEARCH = frozenset({"disabled", "cached", "indexed", "live"})


def build_safety_preamble(*, allow_subagents: bool = False) -> str:
    rule4 = (
        "4. Subagents are enabled for this task; keep spawned subagents strictly scoped to this task and avoid unbounded fan-out.\n"
        if allow_subagents
        else "4. Do not attempt to spawn subagents; execute the assigned task directly as a single worker.\n"
    )
    return (
        "[MANDATORY SAFETY & RESEARCH INTEGRITY RULES]\n"
        "1. Never fabricate, alter, or embellish numbers, test results, logs, or evidence.\n"
        "2. Stay strictly within the assigned workspace, declared writable roots, and sandbox; never escalate permissions beyond what was explicitly granted for this task.\n"
        "3. Do not request, create or delete cloud or cluster compute resources (including GPU pods), run git push or modify live ~/.codex or ~/.gemini configs without explicit user authorization in [TASK GOAL] or [TASK RULES].\n"
        + rule4
    )


SAFETY_PREAMBLE = build_safety_preamble(allow_subagents=False)

_BLIND_EXCLUDE_NAMES = frozenset({
    "AGENTS.md",
    "AGENTS.override.md",
    "CLAUDE.md",
    "GEMINI.md",
    "LAB_LOG.md",
    ".git",
    ".codex",
    ".agents",
    ".claude",
    ".gemini",
})
_BLIND_EXCLUDE_NAMES_LOWER = frozenset(n.lower() for n in _BLIND_EXCLUDE_NAMES)

_BLIND_ALLOWED_ENV_TEMPLATES = frozenset({
    ".env.example",
    ".env.sample",
    ".env.template",
})


def _is_blind_excluded_name(name: str) -> bool:
    low = name.lower()
    if low in _BLIND_EXCLUDE_NAMES_LOWER:
        return True
    if low in (".env", ".envrc", ".env~") or low.startswith(".envrc."):
        return True
    if (low.startswith(".env.") or low.startswith(".env_") or low.startswith(".env-")) and low not in _BLIND_ALLOWED_ENV_TEMPLATES:
        return True
    return False


def _ignore_codex_home_resume_unsafe(directory: str, names: list[str]) -> list[str]:
    """Skip auth.json* and any non-regular/non-directory entry (symlinks, dangling links, FIFOs, sockets)."""
    ignored: list[str] = []
    for name in names:
        low = name.lower()
        if low.startswith("auth.json"):
            ignored.append(name)
            continue
        try:
            st = os.lstat(os.path.join(directory, name))
        except OSError:
            ignored.append(name)
            continue
        if not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
            ignored.append(name)
    return ignored


def copy_codex_home_for_resume(src: Path, dst: Path) -> None:
    """Safely copy a prior attempt's codex_home without auth.json or dereferencing symlinks."""
    shutil.copytree(src, dst, symlinks=False, ignore=_ignore_codex_home_resume_unsafe)


def resolve_auth_source(override: str | Path | None = None) -> Path:
    raw = override if override is not None else os.environ.get("AI_BRIDGE_CODEX_AUTH")
    return Path(raw).expanduser() if raw else DEFAULT_REAL_AUTH


def validate_extra_toml(extra_toml: str) -> str:
    """Validate optional extra TOML snippet and reject core isolation overrides."""
    stripped = (extra_toml or "").strip()
    if not stripped:
        return ""
    try:
        parsed = tomllib.loads(stripped)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"Invalid extra TOML: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError("extra TOML must decode to a table")
    forbidden = sorted(k for k in parsed.keys() if k in _FORBIDDEN_EXTRA_TOML_KEYS)
    if forbidden:
        raise ValueError(f"extra TOML cannot override core isolation key(s): {', '.join(forbidden)}")
    return stripped


def build_codex_home(
    codex_home: Path,
    *,
    model: str | None = None,
    effort: str,
    auth_source: Path | None = None,
    web_search: str = "disabled",
    extra_toml: str = "",
    compute_rules: str = "",
) -> Path:
    """Create isolated CODEX_HOME (0700) with symlinked auth.json and memories disabled."""
    if web_search not in _VALID_CODEX_WEB_SEARCH:
        raise ValueError(f"web_search must be one of {sorted(_VALID_CODEX_WEB_SEARCH)}")
    extra_clean = validate_extra_toml(extra_toml)
    toml_lines = [
        f"model_reasoning_effort = {json.dumps(effort)}",
        f"web_search = {json.dumps(web_search)}",
    ]
    if model is not None:
        if not isinstance(model, str) or not model.strip():
            raise ValueError("model must be a non-empty string")
        toml_lines.insert(0, f"model = {json.dumps(model)}")
    # A clean child may have no copy of its parent's turn/start prompt.
    if compute_rules:
        toml_lines.append(f"developer_instructions = {json.dumps(compute_rules, ensure_ascii=False)}")
    if extra_clean:
        toml_lines.append("")
        toml_lines.append(extra_clean)
    toml_lines.extend([
        "",
        "[features]",
        "memories = false",
        "external_agent_memory_import = false",
    ])
    cfg_text = "\n".join(toml_lines) + "\n"
    try:
        combined = tomllib.loads(cfg_text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"Combined config.toml is invalid TOML: {exc}") from exc
    if (
        combined.get("model") != model
        or combined.get("model_reasoning_effort") != effort
        or combined.get("web_search") != web_search
        or combined.get("features") != {"memories": False, "external_agent_memory_import": False}
    ):
        raise ValueError("Combined config.toml violated core isolation keys or [features] table")
    if extra_clean:
        parsed_extra = tomllib.loads(extra_clean)
        missing_top = sorted(k for k in parsed_extra if k not in combined)
        if missing_top:
            raise ValueError(f"extra TOML top-level key(s) misplaced: {', '.join(missing_top)}")

    codex_home.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(codex_home, 0o700)
    src_auth = resolve_auth_source(auth_source)
    link = codex_home / "auth.json"
    if link.exists() or link.is_symlink():
        scrub_auth(codex_home)
    if src_auth.exists():
        os.symlink(str(src_auth), str(link))
    cfg_path = codex_home / "config.toml"
    cfg_path.write_text(cfg_text, encoding="utf-8")
    os.chmod(cfg_path, 0o600)
    return codex_home


def scrub_auth(codex_home: Path) -> dict[str, Any]:
    """Unlink auth.json inside isolated codex_home using O_NOFOLLOW dir_fd without ever following a symlinked codex_home."""
    info: dict[str, Any] = {
        "auth_existed": False,
        "auth_symlink_intact_before_scrub": False,
        "auth_symlink_replaced": False,
        "auth_scrubbed": False,
    }
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        dfd = os.open(str(codex_home), flags)
    except FileNotFoundError:
        info["auth_scrubbed"] = True
        return info
    except OSError as exc:
        info["error"] = str(exc)
        return info
    try:
        try:
            st = os.lstat("auth.json", dir_fd=dfd)
        except FileNotFoundError:
            info["auth_scrubbed"] = True
            return info
        except OSError as exc:
            info["error"] = str(exc)
            return info

        info["auth_existed"] = True
        is_link = stat.S_ISLNK(st.st_mode)
        info["auth_symlink_intact_before_scrub"] = is_link
        info["auth_symlink_replaced"] = not is_link
        try:
            os.unlink("auth.json", dir_fd=dfd)
            try:
                os.lstat("auth.json", dir_fd=dfd)
                info["auth_scrubbed"] = False
            except FileNotFoundError:
                info["auth_scrubbed"] = True
        except OSError as exc:
            info["auth_scrubbed"] = False
            info["error"] = str(exc)
        return info
    finally:
        try:
            os.close(dfd)
        except OSError:
            pass


_SAFE_GIT_COMMIT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/~^-]{0,127}$")


def _ignore_excluded_and_symlinks(directory: str, names: list[str]) -> list[str]:
    ignored: list[str] = []
    for name in names:
        if _is_blind_excluded_name(name):
            ignored.append(name)
            continue
        try:
            st = os.lstat(os.path.join(directory, name))
        except OSError:
            ignored.append(name)
            continue
        if not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
            ignored.append(name)
    return ignored


def _write_snapshot_manifest(
    attempt_dir: Path,
    snap_resolved: Path,
    *,
    source: str,
    git_commit: str,
    resolved_sha: str | None,
    input_files: tuple[str, ...],
    excluded_input_files: Sequence[str] = (),
    gitignore_applied: bool | None = None,
) -> dict[str, Any]:
    files_list: list[dict[str, Any]] = []
    for p in sorted(snap_resolved.rglob("*")):
        if p.is_file() and not p.is_symlink():
            h = hashlib.sha256()
            sz = 0
            with p.open("rb") as fh:
                while True:
                    chunk = fh.read(65536)
                    if not chunk:
                        break
                    sz += len(chunk)
                    h.update(chunk)
            files_list.append({
                "path": p.relative_to(snap_resolved).as_posix(),
                "bytes": sz,
                "sha256": h.hexdigest(),
            })
    manifest: dict[str, Any] = {
        "source": source,
        "git_commit_requested": git_commit or None,
        "git_commit_resolved": resolved_sha,
        "input_files": list(input_files),
        "excluded_input_files": list(excluded_input_files),
        "files": files_list,
    }
    if gitignore_applied is not None:
        manifest["gitignore_applied"] = bool(gitignore_applied)
    manifest_path = attempt_dir / "snapshot_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.chmod(manifest_path, 0o600)
    return manifest


def build_blind_snapshot(
    attempt_dir: Path,
    *,
    cwd: Path,
    input_files: tuple[str, ...] = (),
    git_commit: str = "",
) -> Path:
    """Assemble an isolated read-only snapshot excluding AGENTS.md, LAB_LOG.md, symlinks, and prior conclusions."""
    snap = attempt_dir / "blind_workspace"
    if snap.exists():
        shutil.rmtree(snap)
    snap.mkdir(mode=0o700, parents=True, exist_ok=True)
    snap_resolved = snap.resolve()
    src_root = cwd.resolve()
    try:
        attempt_dir.resolve().relative_to(src_root)
    except ValueError:
        pass
    else:
        raise ValueError(f"blind_review cwd cannot contain dispatch attempt directory: {src_root}")

    excluded_input_files: list[str] = []

    def _record_excluded(item: str) -> None:
        if item not in excluded_input_files:
            excluded_input_files.append(item)

    def _finalize_snapshot(
        *,
        source: str,
        git_commit_req: str,
        resolved_sha_val: str | None,
        gitignore_applied: bool | None = None,
    ) -> Path:
        manifest = _write_snapshot_manifest(
            attempt_dir,
            snap_resolved,
            source=source,
            git_commit=git_commit_req,
            resolved_sha=resolved_sha_val,
            input_files=input_files,
            excluded_input_files=excluded_input_files,
            gitignore_applied=gitignore_applied,
        )
        if not manifest["files"]:
            shutil.rmtree(snap, ignore_errors=True)
            try:
                (attempt_dir / "snapshot_manifest.json").unlink()
            except OSError:
                pass
            raise ValueError(
                f"blind_review snapshot contains no eligible files "
                f"(excluded_input_files={excluded_input_files!r})"
            )
        return snap

    if git_commit:
        if not _SAFE_GIT_COMMIT.fullmatch(git_commit):
            raise ValueError(f"Invalid git_commit ref: {git_commit!r}")
        rev_proc = subprocess.run(
            ["git", "rev-parse", "--verify", "--end-of-options", f"{git_commit}^{{commit}}"],
            cwd=str(src_root),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        if rev_proc.returncode != 0:
            raise ValueError(
                f"Invalid or unknown git_commit {git_commit!r}: "
                f"{rev_proc.stderr.decode('utf-8', errors='replace').strip()}"
            )
        resolved_sha = rev_proc.stdout.decode("utf-8", errors="replace").strip()

        ls_proc = subprocess.run(
            ["git", "ls-tree", "-r", "-z", resolved_sha],
            cwd=str(src_root),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        if ls_proc.returncode != 0:
            raise ValueError(
                f"git ls-tree failed for {git_commit}: "
                f"{ls_proc.stderr.decode('utf-8', errors='replace').strip()}"
            )
        tree_entries: dict[str, tuple[str, str, str]] = {}
        for raw_entry in ls_proc.stdout.split(b"\x00"):
            if not raw_entry:
                continue
            tab_idx = raw_entry.find(b"\t")
            if tab_idx < 0:
                continue
            meta_parts = raw_entry[:tab_idx].decode("utf-8", errors="replace").split()
            entry_path = raw_entry[tab_idx + 1 :].decode("utf-8", errors="surrogateescape")
            if len(meta_parts) >= 3:
                tree_entries[entry_path] = (meta_parts[0], meta_parts[1], meta_parts[2])

        selected_blobs: dict[str, tuple[str, str]] = {}
        requested_non_excluded = False
        if input_files:
            raw_cwd_norm = Path(os.path.normpath(str(cwd.expanduser())))
            for rel in input_files:
                raw_path = Path(rel)
                if raw_path.is_absolute():
                    norm_abs = Path(os.path.normpath(str(raw_path)))
                    rel_path = None
                    for root_cand in (src_root, raw_cwd_norm):
                        try:
                            rel_path = norm_abs.relative_to(root_cand)
                            break
                        except ValueError:
                            continue
                    if rel_path is None:
                        raise ValueError(f"blind_review input_file outside cwd: {rel}")
                else:
                    rel_path = raw_path
                if ".." in rel_path.parts or rel_path.is_absolute():
                    raise ValueError(f"blind_review input_file traversal blocked: {rel}")
                if any(_is_blind_excluded_name(part) for part in rel_path.parts):
                    _record_excluded(rel)
                    continue
                rel_posix = rel_path.as_posix().rstrip("/")
                while rel_posix.startswith("./"):
                    rel_posix = rel_posix[2:]
                if not rel_posix or rel_posix == ".":
                    raise ValueError(f"Invalid blind_review input_file path: {rel}")
                requested_non_excluded = True
                if rel_posix in tree_entries:
                    mode, obj_type, oid = tree_entries[rel_posix]
                    if mode == "120000":
                        raise ValueError(f"blind_review refuses symlink input_file in commit {git_commit}: {rel}")
                    if obj_type != "blob" or mode not in ("100644", "100755"):
                        raise ValueError(
                            f"blind_review unsupported git object for input_file in commit {git_commit}: {rel}"
                        )
                    selected_blobs[rel_posix] = (mode, oid)
                    continue
                dir_prefix = rel_posix + "/"
                dir_matches = [(p, meta) for p, meta in tree_entries.items() if p.startswith(dir_prefix)]
                if not dir_matches:
                    raise ValueError(f"blind_review input_file not found in commit {git_commit}: {rel}")
                has_regular = False
                has_symlink = False
                for entry_p, (mode, obj_type, oid) in dir_matches:
                    ep_path = Path(entry_p)
                    if ep_path.is_absolute() or ".." in ep_path.parts:
                        continue
                    if any(_is_blind_excluded_name(part) for part in ep_path.parts):
                        _record_excluded(entry_p)
                        continue
                    if mode == "120000":
                        has_symlink = True
                    elif obj_type == "blob" and mode in ("100644", "100755"):
                        has_regular = True
                        selected_blobs[entry_p] = (mode, oid)
                if not has_regular:
                    if has_symlink:
                        raise ValueError(f"blind_review refuses symlink input_file in commit {git_commit}: {rel}")
                    raise ValueError(
                        f"blind_review input_file has no eligible regular files in commit {git_commit}: {rel}"
                    )
        else:
            for entry_p, (mode, obj_type, oid) in tree_entries.items():
                ep_path = Path(entry_p)
                if ep_path.is_absolute() or ".." in ep_path.parts:
                    continue
                if any(_is_blind_excluded_name(part) for part in ep_path.parts):
                    continue
                if obj_type == "blob" and mode in ("100644", "100755"):
                    selected_blobs[entry_p] = (mode, oid)

        if input_files and not requested_non_excluded:
            shutil.rmtree(snap, ignore_errors=True)
            raise ValueError(
                f"blind_review snapshot contains no eligible files; all requested input_files were excluded: "
                f"{excluded_input_files!r}"
            )

        ordered_blobs = sorted(selected_blobs.items())
        if ordered_blobs:
            batch_in = ("\n".join(oid for _, (_, oid) in ordered_blobs) + "\n").encode("ascii")
            cat_proc = subprocess.run(
                ["git", "cat-file", "--batch"],
                cwd=str(src_root),
                input=batch_in,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            if cat_proc.returncode != 0:
                raise ValueError(
                    f"git cat-file failed for {git_commit}: "
                    f"{cat_proc.stderr.decode('utf-8', errors='replace').strip()}"
                )
            out = cat_proc.stdout
            pos = 0
            extracted_paths: set[str] = set()
            for entry_p, (mode, expected_oid) in ordered_blobs:
                nl = out.find(b"\n", pos)
                if nl < 0:
                    raise ValueError(f"git cat-file truncated header for {entry_p} in {git_commit}")
                header = out[pos:nl].decode("utf-8", errors="replace").split()
                pos = nl + 1
                if len(header) != 3 or header[0] != expected_oid or header[1] != "blob":
                    raise ValueError(
                        f"git cat-file unexpected object for {entry_p} in {git_commit}: {' '.join(header)}"
                    )
                size = int(header[2])
                if pos + size > len(out):
                    raise ValueError(f"git cat-file truncated blob for {entry_p} in {git_commit}")
                blob_bytes = out[pos : pos + size]
                pos += size
                if pos < len(out) and out[pos : pos + 1] == b"\n":
                    pos += 1
                mpath = Path(entry_p)
                if mpath.is_absolute() or ".." in mpath.parts or any(_is_blind_excluded_name(part) for part in mpath.parts):
                    continue
                dst = (snap_resolved / mpath).resolve()
                try:
                    dst.relative_to(snap_resolved)
                except ValueError as exc:
                    raise ValueError(f"blind_review destination traversal blocked: {entry_p}") from exc
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(blob_bytes)
                if mode == "100755":
                    os.chmod(dst, 0o755)
                extracted_paths.add(entry_p)
            if extracted_paths != set(selected_blobs.keys()):
                missing_ext = sorted(set(selected_blobs.keys()) - extracted_paths)
                raise ValueError(
                    f"blind_review git_commit {git_commit!r} missing extracted files: {', '.join(missing_ext)}"
                )
        elif requested_non_excluded:
            raise ValueError(f"blind_review git_commit {git_commit!r} extracted no regular files for requested input_files")

        return _finalize_snapshot(
            source="git_commit",
            git_commit_req=git_commit,
            resolved_sha_val=resolved_sha,
        )

    if input_files:
        cwd_abs = Path(cwd).absolute()
        for rel in input_files:
            raw_path = Path(rel)
            candidate = raw_path if raw_path.is_absolute() else (src_root / raw_path)
            if candidate.is_symlink():
                shutil.rmtree(snap, ignore_errors=True)
                raise ValueError(f"blind_review refuses symlink input_file: {rel}")
            if not raw_path.is_absolute():
                cur_comp = src_root
                for part in raw_path.parts:
                    if part in ("", "."):
                        continue
                    if part == "..":
                        cur_comp = cur_comp.parent
                        continue
                    cur_comp = cur_comp / part
                    if cur_comp.is_symlink():
                        shutil.rmtree(snap, ignore_errors=True)
                        raise ValueError(f"blind_review refuses symlink component in input_file: {rel}")
            else:
                cur_up = candidate
                while cur_up != src_root and cur_up != cwd_abs and cur_up != cur_up.parent:
                    if cur_up.is_symlink():
                        shutil.rmtree(snap, ignore_errors=True)
                        raise ValueError(f"blind_review refuses symlink component in input_file: {rel}")
                    try:
                        if cur_up.exists() and cur_up.resolve() == src_root:
                            break
                    except OSError:
                        pass
                    cur_up = cur_up.parent
            src = candidate.resolve()
            try:
                safe_rel = src.relative_to(src_root)
            except ValueError as exc:
                shutil.rmtree(snap, ignore_errors=True)
                raise ValueError(f"blind_review input_file outside cwd: {rel}") from exc
            if not safe_rel.parts or str(safe_rel) == ".":
                shutil.rmtree(snap, ignore_errors=True)
                raise ValueError(f"Invalid blind_review input_file path: {rel}")
            check_parts = safe_rel.parts if raw_path.is_absolute() else (*raw_path.parts, *safe_rel.parts)
            if any(_is_blind_excluded_name(part) for part in check_parts):
                _record_excluded(rel)
                continue
            if not src.exists():
                shutil.rmtree(snap, ignore_errors=True)
                raise ValueError(f"blind_review input_file not found: {rel}")
            dst = (snap_resolved / safe_rel).resolve()
            try:
                dst.relative_to(snap_resolved)
            except ValueError as exc:
                raise ValueError(f"blind_review destination traversal blocked: {rel}") from exc
            try:
                src_st = src.lstat()
            except OSError as exc:
                raise ValueError(f"blind_review input_file not accessible: {rel}") from exc
            if stat.S_ISDIR(src_st.st_mode):
                def _ignore_and_record(dirpath: str, names: list[str]) -> list[str]:
                    ignored = _ignore_excluded_and_symlinks(dirpath, names)
                    dp = Path(dirpath)
                    for name in ignored:
                        if _is_blind_excluded_name(name):
                            try:
                                rel_ex = (dp.resolve() / name).relative_to(src_root).as_posix()
                            except (OSError, ValueError):
                                rel_ex = str(Path(rel) / name)
                            _record_excluded(rel_ex)
                    return ignored

                shutil.copytree(
                    src,
                    dst,
                    symlinks=False,
                    ignore=_ignore_and_record,
                    dirs_exist_ok=True,
                )
                has_regular = any(p.is_file() and not p.is_symlink() for p in dst.rglob("*"))
                if not has_regular:
                    shutil.rmtree(snap, ignore_errors=True)
                    raise ValueError(f"blind_review input_file has no eligible regular files: {rel}")
            elif stat.S_ISREG(src_st.st_mode):
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
            else:
                raise ValueError(f"blind_review refuses non-regular input_file: {rel}")
        return _finalize_snapshot(
            source="worktree",
            git_commit_req="",
            resolved_sha_val=None,
        )

    # Fallback: copy cwd files excluding control/review docs, secret .env files, symlinks, .git, and .gitignore (if Git repo)
    gitignore_applied = False
    is_git_worktree = False

    def _has_git_marker(path: Path) -> bool:
        if os.environ.get("GIT_DIR"):
            return True
        across_fs = os.environ.get("GIT_DISCOVERY_ACROSS_FILESYSTEM", "").strip().lower() in ("1", "true", "yes")
        ceilings: set[Path] = set()
        raw_ceil = os.environ.get("GIT_CEILING_DIRECTORIES", "")
        if raw_ceil:
            for item in raw_ceil.split(os.pathsep):
                if item and os.path.isabs(item):
                    try:
                        ceilings.add(Path(item).resolve())
                    except OSError:
                        ceilings.add(Path(os.path.normpath(item)))
        try:
            root_dev = path.stat().st_dev
        except OSError:
            root_dev = None
        for idx, p_chk in enumerate((path, *path.parents)):
            if idx > 0 and p_chk in ceilings:
                break
            if root_dev is not None and not across_fs:
                try:
                    if p_chk.stat().st_dev != root_dev:
                        break
                except OSError:
                    break
            gm = p_chk / ".git"
            try:
                gst = os.lstat(gm)
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError:
                return True
            if idx == 0:
                return True
            if not stat.S_ISDIR(gst.st_mode):
                return True
            try:
                with os.scandir(gm) as it:
                    if any(True for _ in it):
                        return True
            except OSError:
                return True
        return False

    try:
        git_probe_env = dict(os.environ)
        git_probe_env["LC_ALL"] = "C"
        git_probe_env["LANG"] = "C"
        git_probe_env["LANGUAGE"] = "C"
        chk_git = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"],
            cwd=str(src_root),
            env=git_probe_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=5,
            check=False,
        )
    except FileNotFoundError as exc:
        if _has_git_marker(src_root):
            shutil.rmtree(snap, ignore_errors=True)
            raise ValueError(f"blind_review git worktree probe failed (git not found): {exc}") from exc
        chk_git = None
    except Exception as exc:
        shutil.rmtree(snap, ignore_errors=True)
        raise ValueError(f"blind_review git worktree probe failed: {exc}") from exc

    if chk_git is not None:
        if chk_git.returncode == 0:
            rev_out = chk_git.stdout.decode("utf-8", errors="replace").strip()
            if rev_out == "true":
                is_git_worktree = True
            elif rev_out == "false":
                is_git_worktree = False
            else:
                shutil.rmtree(snap, ignore_errors=True)
                raise ValueError(f"blind_review unexpected git rev-parse output: {rev_out!r}")
        else:
            err_txt = chk_git.stderr.decode("utf-8", errors="replace").strip()
            if "not a git repository" in err_txt.lower() and not _has_git_marker(src_root):
                is_git_worktree = False
            else:
                shutil.rmtree(snap, ignore_errors=True)
                raise ValueError(
                    f"blind_review git worktree probe failed (rc={chk_git.returncode}): {err_txt}"
                )

    if is_git_worktree:
        try:
            ls_wt = subprocess.run(
                ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                cwd=str(src_root),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=15,
                check=False,
            )
        except Exception as exc:
            shutil.rmtree(snap, ignore_errors=True)
            raise ValueError(f"blind_review git ls-files failed inside Git worktree: {exc}") from exc
        if ls_wt.returncode != 0:
            shutil.rmtree(snap, ignore_errors=True)
            raise ValueError(
                f"blind_review git ls-files failed inside Git worktree (rc={ls_wt.returncode}): "
                f"{ls_wt.stderr.decode('utf-8', errors='replace').strip()}"
            )
        gitignore_applied = True
        for raw_entry in ls_wt.stdout.split(b"\x00"):
            if not raw_entry:
                continue
            rel_s = raw_entry.decode("utf-8", errors="surrogateescape")
            rel_p = Path(rel_s)
            if rel_p.is_absolute() or ".." in rel_p.parts:
                continue
            if any(_is_blind_excluded_name(part) for part in rel_p.parts):
                continue
            # Reject symlinks at EVERY path component (including tracked directories swapped for symlinks)
            cur_p = src_root
            has_symlink_component = False
            for part in rel_p.parts:
                cur_p = cur_p / part
                if cur_p.is_symlink():
                    has_symlink_component = True
                    break
            if has_symlink_component:
                continue
            cand = src_root / rel_p
            try:
                cst = cand.lstat()
            except OSError:
                continue
            if not stat.S_ISREG(cst.st_mode):
                continue
            try:
                resolved_cand = cand.resolve()
                safe_rel = resolved_cand.relative_to(src_root)
            except (OSError, ValueError):
                continue
            if any(_is_blind_excluded_name(part) for part in safe_rel.parts):
                continue
            dst = (snap_resolved / safe_rel).resolve()
            try:
                dst.relative_to(snap_resolved)
            except ValueError:
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(resolved_cand, dst)
    else:
        for entry in src_root.iterdir():
            if _is_blind_excluded_name(entry.name) or entry.is_symlink():
                continue
            dst = snap_resolved / entry.name
            if entry.is_dir():
                shutil.copytree(
                    entry,
                    dst,
                    symlinks=False,
                    ignore=_ignore_excluded_and_symlinks,
                    dirs_exist_ok=True,
                )
            elif entry.is_file():
                shutil.copy2(entry, dst)
    return _finalize_snapshot(
        source="worktree",
        git_commit_req="",
        resolved_sha_val=None,
        gitignore_applied=gitignore_applied,
    )


def _rewrite_prefix(val: str, old_prefixes: tuple[str, ...], new_prefix: str) -> str | None:
    for old_p in old_prefixes:
        if val == old_p:
            return new_prefix
        if val.startswith(old_p + os.sep):
            return new_prefix + val[len(old_p) :]
    return None


def _has_symlink_sidecar(db_path: Path) -> bool:
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(str(db_path) + suffix)
        try:
            if sidecar.is_symlink():
                return True
        except OSError:
            return True
    return False


def relocate_codex_home_for_resume(
    codex_home: Path,
    old_codex_home: Path,
    *,
    old_cwd: Path | None = None,
    new_cwd: Path | None = None,
) -> dict[str, Any]:
    """Rewrite absolute old_codex_home (and optionally old_cwd) paths inside copied SQLite state DBs."""
    new_root = str(codex_home.resolve())
    old_prefixes_list: list[str] = []
    for cand in (str(old_codex_home.resolve()), str(old_codex_home)):
        cand = cand.rstrip(os.sep)
        if cand and cand != new_root and cand not in old_prefixes_list:
            old_prefixes_list.append(cand)
    old_prefixes = tuple(sorted(old_prefixes_list, key=len, reverse=True))

    cwd_old_prefixes: tuple[str, ...] = ()
    new_cwd_str = ""
    if old_cwd is not None and new_cwd is not None:
        new_cwd_str = str(new_cwd.resolve())
        c_list: list[str] = []
        for cand in (str(old_cwd.resolve()), str(old_cwd)):
            cand = cand.rstrip(os.sep)
            if cand and cand != new_cwd_str and cand not in c_list:
                c_list.append(cand)
        cwd_old_prefixes = tuple(sorted(c_list, key=len, reverse=True))

    summary: dict[str, Any] = {"dbs_scanned": 0, "rows_updated": 0, "errors": []}
    if codex_home.is_symlink():
        summary["errors"].append("refused symlink codex_home")
        return summary
    if not codex_home.is_dir() or (not old_prefixes and not cwd_old_prefixes):
        return summary

    db_paths: list[Path] = []
    seen_db: set[Path] = set()
    for pattern in ("*.sqlite", "*.sqlite3", "*.db"):
        for p in sorted(codex_home.rglob(pattern)):
            if p.is_symlink() or not p.is_file():
                continue
            rp = p.resolve()
            if rp in seen_db:
                continue
            seen_db.add(rp)
            db_paths.append(p)

    _non_text_tokens = ("INT", "REAL", "FLOA", "DOUB", "BLOB", "BOOL", "NUM")
    for db_path in db_paths:
        summary["dbs_scanned"] += 1
        if _has_symlink_sidecar(db_path):
            summary["errors"].append(f"{db_path.name}: refused symlink SQLite sidecar")
            continue
        con: sqlite3.Connection | None = None
        try:
            con = sqlite3.connect(str(db_path), timeout=5.0)
            cur = con.cursor()
            tables = [
                row[0]
                for row in cur.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
                if isinstance(row[0], str)
            ]
            for tbl in tables:
                q_tbl = '"' + tbl.replace('"', '""') + '"'
                try:
                    cur.execute("SAVEPOINT reloc_tbl")
                    cols = cur.execute(f"PRAGMA table_info({q_tbl})").fetchall()
                    target_cols: list[tuple[str, bool]] = []
                    for col in cols:
                        cname = str(col[1])
                        ctype = str(col[2] or "").upper()
                        if ctype and any(tok in ctype for tok in _non_text_tokens):
                            continue
                        clow = cname.lower()
                        if clow in ("rollout_path", "rollout") or clow.endswith("_path") or clow == "path":
                            target_cols.append((cname, False))
                        elif clow == "cwd" and cwd_old_prefixes:
                            target_cols.append((cname, True))
                    tbl_updated = 0
                    for cname, is_cwd in target_cols:
                        q_col = '"' + cname.replace('"', '""') + '"'
                        vals = cur.execute(
                            f"SELECT DISTINCT {q_col} FROM {q_tbl} WHERE typeof({q_col})='text'"
                        ).fetchall()
                        for (val,) in vals:
                            if not isinstance(val, str):
                                continue
                            new_val: str | None = None
                            if is_cwd:
                                new_val = _rewrite_prefix(val, cwd_old_prefixes, new_cwd_str)
                            else:
                                new_val = _rewrite_prefix(val, old_prefixes, new_root)
                                if new_val is None and cwd_old_prefixes:
                                    new_val = _rewrite_prefix(val, cwd_old_prefixes, new_cwd_str)
                            if new_val is not None and new_val != val:
                                cur.execute(
                                    f"UPDATE {q_tbl} SET {q_col} = ? WHERE typeof({q_col})='text' AND {q_col} = ?",
                                    (new_val, val),
                                )
                                tbl_updated += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 1
                    cur.execute("RELEASE SAVEPOINT reloc_tbl")
                    if tbl_updated:
                        con.commit()
                        summary["rows_updated"] += tbl_updated
                except sqlite3.Error as tbl_exc:
                    try:
                        cur.execute("ROLLBACK TO SAVEPOINT reloc_tbl")
                        cur.execute("RELEASE SAVEPOINT reloc_tbl")
                    except sqlite3.Error:
                        pass
                    summary["errors"].append(f"{db_path.name}.{tbl}: {tbl_exc}")
            try:
                cur.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
        except sqlite3.Error as exc:
            summary["errors"].append(f"{db_path.name}: {exc}")
        finally:
            if con is not None:
                try:
                    con.close()
                except sqlite3.Error:
                    pass
    return summary


def sanitize_rollout_for_resume(codex_home: Path, thread_id: str | None) -> dict[str, Any]:
    """Trim an incomplete torn JSON line left by SIGKILL while preserving valid lines lacking only LF."""
    if not thread_id or codex_home.is_symlink() or not codex_home.is_dir():
        return {"found": False, "repaired": False, "path": None}
    matches = [
        p
        for p in sorted(codex_home.rglob(f"*{glob.escape(thread_id)}*.jsonl"))
        if p.is_file() and not p.is_symlink()
    ]
    if not matches:
        return {"found": False, "repaired": False, "path": None}
    path = matches[-1]
    raw = path.read_bytes()
    if not raw:
        return {"found": True, "repaired": False, "path": str(path)}
    lines = raw.splitlines()
    trailing_nl = raw.endswith(b"\n")
    last_ok = False
    if lines:
        try:
            json.loads(lines[-1].decode("utf-8"))
            last_ok = True
        except (UnicodeDecodeError, ValueError):
            last_ok = False
    if trailing_nl and last_ok:
        return {"found": True, "repaired": False, "path": str(path)}
    if last_ok and not trailing_nl:
        path.write_bytes(b"\n".join(lines) + b"\n")
        return {"found": True, "repaired": True, "path": str(path)}
    kept = lines[:-1] if lines else []
    path.write_bytes(b"\n".join(kept) + (b"\n" if kept else b""))
    return {"found": True, "repaired": True, "path": str(path)}


def _strip_dispatch_prompt_body(text: str) -> str:
    """Strip ONLY our own Dispatch prompt block while preserving any text prepended or appended by hooks."""
    start_marker = "[MANDATORY SAFETY & RESEARCH INTEGRITY RULES]"
    end_marker = "Use worker_verdict='FAIL' if a review finds defects or checks fail (execution still completes normally)."
    idx = text.find(start_marker)
    if idx < 0:
        idx = text.find("[TASK GOAL]")
    if idx < 0:
        return text
    end_idx = text.rfind(end_marker, idx)
    if end_idx >= 0:
        return text[:idx] + text[end_idx + len(end_marker) :]
    return text[:idx]


_ROLLOUT_USAGE_FIELDS = (
    "input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
    "total_tokens",
)
_ROLLOUT_CORE_USAGE_FIELDS = (
    "input_tokens",
    "cached_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
    "total_tokens",
)


def _norm_rollout_usage(raw: Any) -> dict[str, int] | None:
    if not isinstance(raw, dict):
        return None
    out: dict[str, int] = {}
    for k in _ROLLOUT_USAGE_FIELDS:
        v = raw.get(k)
        if isinstance(v, bool):
            continue
        if isinstance(v, int):
            out[k] = v
        elif isinstance(v, float) and v.is_integer():
            out[k] = int(v)
    if not out:
        return None
    if "total_tokens" not in out and "input_tokens" in out and "output_tokens" in out:
        out["total_tokens"] = out["input_tokens"] + out["output_tokens"]
    return out


def _sum_rollout_usages(items: list[dict[str, int]]) -> tuple[dict[str, int] | None, bool]:
    """Sum normalized usage dicts; returns (summed, incomplete)."""
    if not items:
        return None, False
    acc: dict[str, int] = {}
    incomplete = False
    for u in items:
        if not acc:
            acc = dict(u)
            continue
        for k in _ROLLOUT_CORE_USAGE_FIELDS:
            in_a = k in acc
            in_u = k in u
            if in_a and in_u:
                acc[k] += u[k]
            elif in_a != in_u:
                incomplete = True
                acc.pop(k, None)
        in_cw_a = "cache_write_input_tokens" in acc
        in_cw_u = "cache_write_input_tokens" in u
        if in_cw_a and in_cw_u:
            acc["cache_write_input_tokens"] += u["cache_write_input_tokens"]
        elif in_cw_u and u["cache_write_input_tokens"] > 0:
            incomplete = True
            acc["cache_write_input_tokens"] = u["cache_write_input_tokens"]
        elif in_cw_a and acc["cache_write_input_tokens"] == 0 and not in_cw_u:
            acc.pop("cache_write_input_tokens", None)
        elif in_cw_a and acc["cache_write_input_tokens"] > 0 and not in_cw_u:
            incomplete = True
    return acc, incomplete


def _append_unique(dst: list[str], val: Any) -> None:
    if isinstance(val, str):
        s = val.strip()
        if s and s not in dst:
            dst.append(s)


def _read_first_session_meta(path: Path) -> dict[str, Any] | None:
    try:
        with path.open("rb") as fh:
            for _ in range(16):
                raw_ln = fh.readline()
                if not raw_ln:
                    break
                try:
                    obj = json.loads(raw_ln.decode("utf-8", errors="replace"))
                except ValueError:
                    continue
                if isinstance(obj, dict) and obj.get("type") == "session_meta":
                    pay = obj.get("payload")
                    return pay if isinstance(pay, dict) else None
    except OSError:
        return None
    return None


def _parse_child_rollout(
    path: Path,
    sid: str,
    root_tid: str,
    parent_tid: str,
    depth: int,
    agent_path: str | None,
    *,
    expected_turn_id: str | None,
    is_resume_attempt: bool,
    seen_response_ids: set[str],
    compute_rules: str = "",
) -> dict[str, Any] | None:
    """Parse a descendant subagent rollout file, filtering out forked parent prefix and prior attempts."""
    own_section = True
    records: list[dict[str, int]] = []
    token_count_snaps: list[dict[str, int]] = []
    last_thread_usage: dict[str, int] | None = None
    observed_models: list[str] = []
    spawn_calls = 0
    seen_root_turn_ids: set[str] = set()
    active_turns: set[str] = set()
    completed_turns: set[str] = set()
    aborted_turns: set[str] = set()
    matching_events = 0
    has_other_attempt_events = False
    rules_seen = False

    try:
        with path.open("rb") as fh:
            for raw_ln in fh:
                try:
                    obj = json.loads(raw_ln.decode("utf-8", errors="replace"))
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                otype = obj.get("type")
                pay = obj.get("payload")
                if not isinstance(pay, dict):
                    continue
                # Forked children can receive the policy via the copied prefix.
                # This is evidence of context, never a new response or token charge.
                if (
                    compute_rules and not rules_seen and otype == "response_item"
                    and pay.get("type") == "message" and pay.get("role") == "developer"
                ):
                    rules_seen = any(
                        isinstance(part, dict) and part.get("text") == compute_rules
                        for part in pay.get("content") or []
                    )
                if otype == "session_meta":
                    meta_id = pay.get("id")
                    if meta_id == sid:
                        own_section = True
                    elif isinstance(meta_id, str) and meta_id:
                        own_section = False
                    continue

                if otype == "event_msg" and pay.get("type") == "thread_settings_applied":
                    if pay.get("thread_id") == sid:
                        own_section = True
                        ts = pay.get("thread_settings")
                        if isinstance(ts, dict):
                            _append_unique(observed_models, ts.get("model"))
                    continue

                if otype == "token_usage_record":
                    if pay.get("thread_id") != sid:
                        continue
                    own_section = True
                    sess_id = pay.get("session_id")
                    if isinstance(sess_id, str) and sess_id and sess_id != root_tid:
                        continue
                    rtid = pay.get("root_turn_id")
                    if isinstance(rtid, str) and rtid:
                        seen_root_turn_ids.add(rtid)
                        if expected_turn_id and rtid != expected_turn_id:
                            has_other_attempt_events = True
                            continue
                    matching_events += 1
                    _append_unique(observed_models, pay.get("model"))
                    tid_turn = pay.get("turn_id")
                    if isinstance(tid_turn, str) and tid_turn:
                        active_turns.add(tid_turn)
                    rid = pay.get("response_id")
                    if isinstance(rid, str) and rid:
                        if rid in seen_response_ids:
                            continue
                        seen_response_ids.add(rid)
                    u = _norm_rollout_usage(pay.get("usage"))
                    if u is not None:
                        records.append(u)
                    ttu = _norm_rollout_usage(pay.get("thread_token_usage"))
                    if ttu is not None:
                        last_thread_usage = ttu
                    continue

                if otype == "event_msg" and pay.get("type") == "task_started":
                    ta = pay.get("turn_attribution") if isinstance(pay.get("turn_attribution"), dict) else {}
                    t_turn = ta.get("turn_id") or pay.get("turn_id")
                    t_parent = ta.get("parent_turn_id")
                    t_root = ta.get("root_turn_id") or pay.get("root_turn_id")
                    # Copied parent turn prefix has parent_turn_id=None and turn_id == expected_turn_id
                    if not own_section and (t_parent or (isinstance(t_turn, str) and expected_turn_id and t_turn != expected_turn_id)):
                        own_section = True
                    if not own_section:
                        continue
                    if isinstance(t_root, str) and t_root:
                        seen_root_turn_ids.add(t_root)
                        if expected_turn_id and t_root != expected_turn_id:
                            has_other_attempt_events = True
                            continue
                    matching_events += 1
                    if isinstance(t_turn, str) and t_turn:
                        active_turns.add(t_turn)
                    continue

                if not own_section:
                    continue

                if otype == "event_msg" and pay.get("type") == "task_complete":
                    t_root = pay.get("root_turn_id")
                    if isinstance(t_root, str) and t_root:
                        seen_root_turn_ids.add(t_root)
                        if expected_turn_id and t_root != expected_turn_id:
                            has_other_attempt_events = True
                            continue
                    matching_events += 1
                    t_turn = pay.get("turn_id")
                    if isinstance(t_turn, str) and t_turn:
                        completed_turns.add(t_turn)
                elif otype == "event_msg" and pay.get("type") == "turn_aborted":
                    t_root = pay.get("root_turn_id")
                    if isinstance(t_root, str) and t_root:
                        seen_root_turn_ids.add(t_root)
                        if expected_turn_id and t_root != expected_turn_id:
                            has_other_attempt_events = True
                            continue
                    matching_events += 1
                    t_turn = pay.get("turn_id")
                    if isinstance(t_turn, str) and t_turn:
                        aborted_turns.add(t_turn)
                elif otype == "event_msg" and pay.get("type") == "token_count":
                    info = pay.get("info")
                    if isinstance(info, dict):
                        u = _norm_rollout_usage(info.get("total_token_usage"))
                        if u is not None:
                            token_count_snaps.append(u)
                elif otype == "response_item" and pay.get("type") in ("function_call", "custom_tool_call"):
                    if pay.get("name") == "spawn_agent":
                        spawn_calls += 1
                elif otype == "turn_context":
                    _append_unique(observed_models, pay.get("model"))
    except OSError:
        return {
            "thread_id": sid,
            "parent_thread_id": parent_tid,
            "depth": depth,
            "agent_path": agent_path,
            "status": "unreadable",
            "usage": None,
            "incomplete": True,
            "response_count": 0,
            "observed_models": [],
            "spawn_agent_calls": 0,
        }

    # Filter out descendant rollouts that belong exclusively to a different attempt
    if expected_turn_id:
        if seen_root_turn_ids and expected_turn_id not in seen_root_turn_ids:
            return None
        if is_resume_attempt and not seen_root_turn_ids and matching_events == 0:
            return None

    child_incomplete = False
    usage_sum: dict[str, int] | None = None
    if records:
        usage_sum, sum_inc = _sum_rollout_usages(records)
        if sum_inc:
            child_incomplete = True
        if (
            not has_other_attempt_events
            and last_thread_usage is not None
            and usage_sum is not None
            and last_thread_usage.get("total_tokens", 0) > usage_sum.get("total_tokens", 0)
        ):
            child_incomplete = True
    elif token_count_snaps and not has_other_attempt_events:
        usage_sum = dict(token_count_snaps[-1])
    else:
        child_incomplete = True

    if aborted_turns:
        child_incomplete = True
    if active_turns and not active_turns.issubset(completed_turns):
        child_incomplete = True
    if not active_turns and not completed_turns and usage_sum is None:
        child_incomplete = True

    if aborted_turns:
        ch_status = "aborted"
    elif active_turns and active_turns.issubset(completed_turns):
        ch_status = "completed"
    elif completed_turns:
        ch_status = "completed"
    else:
        ch_status = "incomplete"

    return {
        "thread_id": sid,
        "parent_thread_id": parent_tid,
        "depth": depth,
        "agent_path": agent_path,
        "status": ch_status,
        "usage": usage_sum,
        "incomplete": child_incomplete,
        "response_count": len(records),
        "observed_models": observed_models,
        "spawn_agent_calls": spawn_calls,
        "compute_rules_seen": rules_seen,
    }


def rollout_audit(
    codex_home: Path,
    thread_id: str | None,
    *,
    since_byte_offset: int = 0,
    expected_rollout_file: str | None = None,
    expected_turn_id: str | None = None,
    compute_rules: str = "",
    prior_compute_hashes: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Audit isolated Codex rollout JSONL tree for isolation guarantees, model/effort resolution, and token usage."""
    if not thread_id or codex_home.is_symlink() or not codex_home.is_dir():
        return {"found": False}
    matches = [
        p
        for p in sorted(codex_home.rglob(f"*{glob.escape(thread_id)}*.jsonl"))
        if p.is_file() and not p.is_symlink()
    ]
    if not matches:
        return {"found": False}
    p = matches[-1]
    rel_file = str(p.relative_to(codex_home))
    file_size = p.stat().st_size
    effective_offset = since_byte_offset
    if (expected_rollout_file and rel_file != expected_rollout_file) or file_size < since_byte_offset:
        effective_offset = 0
    dev_texts: list[str] = []
    rules_seen_in = None
    unexpected_compute_rules = False
    user_preamble_texts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    attempt_tool_calls: list[dict[str, Any]] = []
    token_counts: list[dict[str, Any]] = []
    attempt_token_counts: list[dict[str, Any]] = []
    session_meta = None
    observed_models_billing: list[str] = []
    observed_models_settings: list[str] = []
    observed_models_context: list[str] = []
    observed_efforts_settings: list[str] = []
    observed_efforts_context: list[str] = []
    resolved_efforts: list[str] = []
    root_attempt_records: list[dict[str, int]] = []
    seen_response_ids: set[str] = set()
    offset = 0
    with p.open("rb") as fh:
        for raw_ln in fh:
            line_start = offset
            offset += len(raw_ln)
            in_attempt = line_start >= effective_offset
            try:
                obj = json.loads(raw_ln.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            otype = obj.get("type")
            pay = obj.get("payload")
            if not isinstance(pay, dict):
                continue
            if otype == "session_meta":
                if session_meta is None:
                    session_meta = {
                        k: pay.get(k)
                        for k in ("id", "source", "originator", "multi_agent_version", "cwd")
                        if k in pay
                    }
            elif otype == "event_msg" and pay.get("type") == "token_count":
                info = pay.get("info")
                if isinstance(info, dict) and isinstance(info.get("total_token_usage"), dict):
                    tc_entry = {
                        "total_token_usage": info.get("total_token_usage"),
                        "last_token_usage": info.get("last_token_usage"),
                    }
                    token_counts.append(tc_entry)
                    if in_attempt:
                        attempt_token_counts.append(tc_entry)
            elif otype == "event_msg" and pay.get("type") == "thread_settings_applied":
                if in_attempt and (not pay.get("thread_id") or pay.get("thread_id") == thread_id):
                    ts = pay.get("thread_settings")
                    if isinstance(ts, dict):
                        _append_unique(observed_models_settings, ts.get("model"))
                        _append_unique(observed_efforts_settings, ts.get("reasoning_effort"))
            elif otype == "turn_context":
                t_turn = pay.get("turn_id")
                if in_attempt and (not expected_turn_id or not t_turn or t_turn == expected_turn_id):
                    _append_unique(observed_models_context, pay.get("model"))
                    _append_unique(observed_efforts_context, pay.get("effort"))
            elif otype == "token_usage_record":
                if pay.get("thread_id") != thread_id:
                    continue
                rtid = pay.get("root_turn_id")
                matches_attempt = (
                    (rtid == expected_turn_id)
                    if (expected_turn_id and isinstance(rtid, str) and rtid)
                    else in_attempt
                )
                if not matches_attempt:
                    continue
                _append_unique(observed_models_billing, pay.get("model"))
                rid = pay.get("response_id")
                if isinstance(rid, str) and rid:
                    if rid in seen_response_ids:
                        continue
                    seen_response_ids.add(rid)
                u = _norm_rollout_usage(pay.get("usage"))
                if u is not None:
                    root_attempt_records.append(u)
            elif otype == "response_item":
                ptype = pay.get("type")
                if ptype == "configuration_update":
                    if in_attempt:
                        reas = pay.get("reasoning")
                        if isinstance(reas, dict):
                            _append_unique(resolved_efforts, reas.get("effort"))
                elif ptype in ("function_call", "custom_tool_call"):
                    tc = {"type": ptype, "name": pay.get("name"), "call_id": pay.get("call_id")}
                    tool_calls.append(tc)
                    if in_attempt:
                        attempt_tool_calls.append(tc)
                elif ptype == "message":
                    role = pay.get("role")
                    parts = pay.get("content") or []
                    txt = "\n".join(c["text"] for c in parts if isinstance(c, dict) and isinstance(c.get("text"), str))
                    if role == "developer":
                        dev_texts.append(txt)
                        for part in parts:
                            text = part.get("text") if isinstance(part, dict) else None
                            if not isinstance(text, str):
                                continue
                            if compute_rules and text == compute_rules:
                                rules_seen_in = "attempt" if in_attempt else "history"
                            elif COMPUTE_HEADER in text:
                                # Older approved versions are valid only in the copied prefix.
                                if in_attempt or hashlib.sha256(text.encode()).hexdigest() not in prior_compute_hashes:
                                    unexpected_compute_rules = True
                    elif role == "user":
                        user_preamble_texts.append(_strip_dispatch_prompt_body(txt))

    all_injected = "\n".join(dev_texts + user_preamble_texts)
    subagent_calls = [
        tc for tc in tool_calls
        if (tc.get("name") or "") in ("spawn_agent", "send_input", "wait_agent", "close_agent", "resume_agent")
        or "agent" in (tc.get("name") or "").lower()
    ]
    attempt_subagent_calls = [
        tc for tc in attempt_tool_calls
        if (tc.get("name") or "") in ("spawn_agent", "send_input", "wait_agent", "close_agent", "resume_agent")
        or "agent" in (tc.get("name") or "").lower()
    ]
    attempt_spawn_calls = sum(1 for tc in attempt_tool_calls if tc.get("name") == "spawn_agent")

    # Discover descendant subagent rollouts rooted at thread_id
    candidate_meta: dict[str, tuple[Path, str, int, str | None]] = {}
    root_resolved = p.resolve()
    for cand in sorted(codex_home.rglob("*.jsonl")):
        if not cand.is_file() or cand.is_symlink():
            continue
        try:
            if cand.resolve() == root_resolved:
                continue
        except OSError:
            continue
        fmeta = _read_first_session_meta(cand)
        if not fmeta:
            continue
        sid = fmeta.get("id")
        if not isinstance(sid, str) or not sid or sid == thread_id:
            continue
        src = fmeta.get("source")
        if not isinstance(src, dict):
            continue
        sub = src.get("subagent")
        if not isinstance(sub, dict):
            continue
        tspawn = sub.get("thread_spawn")
        if not isinstance(tspawn, dict):
            continue
        parent_tid = tspawn.get("parent_thread_id")
        if not isinstance(parent_tid, str) or not parent_tid:
            continue
        depth_raw = tspawn.get("depth")
        depth = depth_raw if isinstance(depth_raw, int) and not isinstance(depth_raw, bool) and depth_raw >= 1 else 1
        agent_path = tspawn.get("agent_path") if isinstance(tspawn.get("agent_path"), str) else None
        candidate_meta[sid] = (cand, parent_tid, depth, agent_path)

    # Fixpoint BFS to include arbitrary descendant depths (depth >= 1)
    tree_ids: set[str] = {thread_id}
    ordered_descendants: list[tuple[str, Path, str, int, str | None]] = []
    changed = True
    while changed:
        changed = False
        for sid, (cpath, ptid, depth, apath) in list(candidate_meta.items()):
            if sid in tree_ids:
                continue
            if ptid in tree_ids:
                tree_ids.add(sid)
                ordered_descendants.append((sid, cpath, ptid, depth, apath))
                changed = True

    is_resume_attempt = effective_offset > 0
    subagent_threads: list[dict[str, Any]] = []
    child_usages: list[dict[str, int]] = []
    incomplete_subagent_threads: list[str] = []
    subagent_usage_incomplete = False
    total_spawn_calls = attempt_spawn_calls
    for sid, cpath, ptid, depth, apath in ordered_descendants:
        parsed_ch = _parse_child_rollout(
            cpath,
            sid,
            thread_id,
            ptid,
            depth,
            apath,
            expected_turn_id=expected_turn_id,
            is_resume_attempt=is_resume_attempt,
            seen_response_ids=seen_response_ids,
            compute_rules=compute_rules,
        )
        if parsed_ch is None:
            continue
        total_spawn_calls += int(parsed_ch.get("spawn_agent_calls") or 0)
        if parsed_ch.get("usage") is not None:
            child_usages.append(parsed_ch["usage"])
        if parsed_ch.get("incomplete"):
            subagent_usage_incomplete = True
            incomplete_subagent_threads.append(sid)
        subagent_threads.append({
            "thread_id": parsed_ch["thread_id"],
            "parent_thread_id": parsed_ch["parent_thread_id"],
            "depth": parsed_ch["depth"],
            "agent_path": parsed_ch["agent_path"],
            "status": parsed_ch["status"],
            "usage": parsed_ch["usage"],
            "incomplete": bool(parsed_ch["incomplete"]),
            "response_count": int(parsed_ch["response_count"]),
            "compute_rules_seen": parsed_ch.get("compute_rules_seen", False),
        })

    subagent_usage, sub_sum_inc = _sum_rollout_usages(child_usages)
    if sub_sum_inc:
        subagent_usage_incomplete = True
    spawned_subagent_count = len(subagent_threads)
    missing_subagent_count = max(0, total_spawn_calls - spawned_subagent_count)
    if missing_subagent_count > 0:
        subagent_usage_incomplete = True

    root_attempt_record_usage, _ = _sum_rollout_usages(root_attempt_records)

    observed_models = observed_models_billing or observed_models_settings or observed_models_context
    observed_efforts = observed_efforts_settings or observed_efforts_context
    observed_model = observed_models[-1] if observed_models else "unknown"
    observed_effort = observed_efforts[-1] if observed_efforts else "unknown"
    resolved_effort = resolved_efforts[-1] if resolved_efforts else "unknown"

    return {
        "found": True,
        "rollout_file": rel_file,
        "rollout_bytes": file_size,
        "session_meta": session_meta,
        "multi_agent_version": (session_meta or {}).get("multi_agent_version"),
        "tool_call_names": [tc["name"] for tc in tool_calls if tc.get("name")],
        "subagent_tool_calls": subagent_calls,
        "attempt_subagent_tool_calls": attempt_subagent_calls,
        "attempt_spawn_agent_calls": total_spawn_calls,
        "spawned_subagent_count": spawned_subagent_count,
        "subagent_threads": subagent_threads,
        "subagent_usage": subagent_usage,
        "subagent_usage_incomplete": subagent_usage_incomplete,
        "incomplete_subagent_threads": incomplete_subagent_threads,
        "missing_subagent_count": missing_subagent_count,
        "root_attempt_record_usage": root_attempt_record_usage,
        "observed_model": observed_model,
        "observed_models": observed_models,
        "observed_effort": observed_effort,
        "resolved_effort": resolved_effort,
        "resolved_efforts": resolved_efforts,
        "memories_v2_injected": (
            "memories_v2" in all_injected
            or "memory_summary" in all_injected
            or "<memory" in all_injected.lower()
            or "MEMORY.md" in all_injected
        ),
        "ai_bridge_hook_recall_injected": (
            "[AI-BRIDGE-RECALL]" in all_injected or "已确认的项目决定" in all_injected
        ),
        "compute_rules_seen_in": rules_seen_in,
        "subagents_with_compute_rules": sum(ch["compute_rules_seen"] for ch in subagent_threads),
        "agents_md_injected": (
            unexpected_compute_rules
            or any("# AGENTS.md" in t for t in dev_texts)
            or any("# AGENTS.md instructions for " in t for t in user_preamble_texts)
            or any(
                "<INSTRUCTIONS>" in t or COMPUTE_START in t or COMPUTE_END in t
                for t in dev_texts + user_preamble_texts
            )
        ),
        "since_byte_offset": effective_offset,
        "token_count_events": len(token_counts),
        "attempt_token_count_events": len(attempt_token_counts),
        "last_token_count": token_counts[-1] if token_counts else None,
        "last_attempt_token_count": attempt_token_counts[-1] if attempt_token_counts else None,
        "attempt_token_counts": attempt_token_counts,
        "token_snapshots": token_counts,
    }
