#!/usr/bin/env bash
set -euo pipefail
umask 077

REPO="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
ORIG_ARGS=("$@")

usage() {
  cat <<'EOF'
Usage: ./install.sh [OPTIONS]

Idempotent installer for AI Bridge (WSL / macOS Antigravity <-> Codex sync & Dispatch).

Options:
  --no-dispatch              Manage Bridge skills and hooks only
  --dispatch-only            Manage only Antigravity's codex-dispatch skill (no hooks)
  --no-skill                 Skip enabling all skills (install only)
  --no-hooks                 Skip enabling prompt hooks (install only)
  --client <codex|antigravity>
                             Limit skill & hook enable/status/uninstall to one client
  --pip                      Also install the Bridge CLI via pip (install only)
  --status                   Print version, skill status, and hook status (read-only)
  --uninstall                Disable hooks and skills (scoped by --client if set); keeps user data
  -h, --help                 Show this help message

By default, install Bridge on both clients and codex-dispatch on Antigravity.
The two Dispatch options also scope --status and --uninstall. No tasks are started.
--dispatch-only excludes --no-dispatch, --client codex, --no-skill and --pip.
EOF
}

ENABLE_SKILL=1
ENABLE_HOOKS=1
INSTALL_PIP=0
NO_SKILL_SET=0
NO_HOOKS_SET=0
MODE="install"
MODE_SET=0
CLIENT=""
SKILL_SCOPE=""

while (($# > 0)); do
  case "$1" in
    --no-dispatch|--dispatch-only)
      if [[ -n "$SKILL_SCOPE" && "$SKILL_SCOPE" != "$1" ]]; then
        echo "Error: --no-dispatch and --dispatch-only are mutually exclusive" >&2
        exit 2
      fi
      SKILL_SCOPE="$1"
      ;;
    --no-skill)
      ENABLE_SKILL=0
      NO_SKILL_SET=1
      ;;
    --no-hooks)
      ENABLE_HOOKS=0
      NO_HOOKS_SET=1
      ;;
    --client)
      if (($# < 2)); then
        echo "Error: --client requires a value (codex or antigravity)" >&2
        exit 2
      fi
      shift
      if [[ -n "$CLIENT" && "$CLIENT" != "$1" ]]; then
        echo "Error: conflicting --client values" >&2
        exit 2
      fi
      case "$1" in
        codex|antigravity) CLIENT="$1" ;;
        *)
          echo "Error: invalid --client '$1' (expected codex or antigravity)" >&2
          exit 2
          ;;
      esac
      ;;
    --pip)
      INSTALL_PIP=1
      ;;
    --status)
      if ((MODE_SET)) && [[ "$MODE" != "status" ]]; then
        echo "Error: --status cannot be combined with --$MODE" >&2
        exit 2
      fi
      MODE="status"
      MODE_SET=1
      ;;
    --uninstall)
      if ((MODE_SET)) && [[ "$MODE" != "uninstall" ]]; then
        echo "Error: --uninstall cannot be combined with --$MODE" >&2
        exit 2
      fi
      MODE="uninstall"
      MODE_SET=1
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Error: unknown option '$1' (use --help for usage)" >&2
      exit 2
      ;;
  esac
  shift
done

if [[ "$MODE" != "install" ]] && ((NO_SKILL_SET || NO_HOOKS_SET || INSTALL_PIP)); then
  echo "Error: --$MODE cannot be combined with --no-skill, --no-hooks, or --pip" >&2
  exit 2
fi
if [[ "$SKILL_SCOPE" == "--dispatch-only" ]]; then
  if [[ "$CLIENT" == "codex" ]] || ((NO_SKILL_SET || INSTALL_PIP)); then
    echo "Error: --dispatch-only cannot be combined with --client codex, --no-skill, or --pip" >&2
    exit 2
  fi
  CLIENT="antigravity"
  ENABLE_HOOKS=0
fi

is_python311() {
  local bin="$1"
  command -v "$bin" >/dev/null 2>&1 || return 1
  "$bin" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1
}

resolve_python() {
  local cand
  if [[ -n "${AI_BRIDGE_PYTHON:-}" ]]; then
    if is_python311 "$AI_BRIDGE_PYTHON"; then
      printf '%s\n' "$AI_BRIDGE_PYTHON"
      return 0
    fi
    echo "Error: AI_BRIDGE_PYTHON ($AI_BRIDGE_PYTHON) must be Python 3.11+." >&2
    exit 1
  fi
  for cand in \
    python3 \
    python3.14 \
    python3.13 \
    python3.12 \
    python3.11 \
    /usr/bin/python3 \
    /opt/homebrew/bin/python3 \
    /opt/homebrew/bin/python3.14 \
    /opt/homebrew/bin/python3.13 \
    /opt/homebrew/bin/python3.12 \
    /opt/homebrew/bin/python3.11 \
    /usr/local/bin/python3 \
    /usr/local/bin/python3.14 \
    /usr/local/bin/python3.13 \
    /usr/local/bin/python3.12 \
    /usr/local/bin/python3.11 \
    /Library/Frameworks/Python.framework/Versions/3.14/bin/python3 \
    /Library/Frameworks/Python.framework/Versions/3.13/bin/python3 \
    /Library/Frameworks/Python.framework/Versions/3.12/bin/python3 \
    /Library/Frameworks/Python.framework/Versions/3.11/bin/python3; do
    if is_python311 "$cand"; then
      printf '%s\n' "$cand"
      return 0
    fi
  done
  local real_home=""
  if command -v python3 >/dev/null 2>&1; then
    real_home="$(python3 -c 'import os, pwd; print(pwd.getpwuid(os.getuid()).pw_dir)' 2>/dev/null || true)"
  fi
  local homes=("$HOME")
  if [[ -n "$real_home" && "$real_home" != "$HOME" ]]; then
    homes+=("$real_home")
  fi
  local h minor
  for h in "${homes[@]}"; do
    for minor in 14 13 12 11; do
      while IFS= read -r cand; do
        if [[ -n "$cand" ]] && is_python311 "$cand"; then
          printf '%s\n' "$cand"
          return 0
        fi
      done < <(
        shopt -s nullglob
        matches=("$h"/.local/share/uv/python/cpython-3."$minor"*/bin/python3)
        for ((i=${#matches[@]}-1; i>=0; i--)); do
          printf '%s\n' "${matches[i]}"
        done
      )
    done
    for cand in \
      "$h/.pyenv/shims/python3" \
      "$h/miniforge3/bin/python3" \
      "$h/miniconda3/bin/python3" \
      "$h/anaconda3/bin/python3" \
      "$h/.local/share/mise/shims/python3"; do
      if is_python311 "$cand"; then
        printf '%s\n' "$cand"
        return 0
      fi
    done
  done
  echo "Error: Python 3.11+ not found (checked PATH, Homebrew, Framework, and uv Python)." >&2
  exit 1
}

check_python() {
  local bin="$1"
  local label="$2"
  if ! command -v "$bin" >/dev/null 2>&1; then
    echo "Error: $label ($bin) not found; Python 3.11+ is required." >&2
    exit 1
  fi
  if ! "$bin" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)'; then
    echo "Error: $label ($bin) must be Python 3.11+ (got $("$bin" --version 2>&1))." >&2
    exit 1
  fi
}

PYTHON_BIN="$(resolve_python)"
if [[ -n "${AI_BRIDGE_PYTHON:-}" ]]; then
  export AI_BRIDGE_PYTHON
fi

CLIENT_ARGS=()
if [[ -n "$CLIENT" ]]; then
  CLIENT_ARGS=(--client "$CLIENT")
fi

skill_action() {
  "$PYTHON_BIN" -IB "$REPO/scripts/skill.py" "$1" ${SKILL_SCOPE:+"$SKILL_SCOPE"} ${CLIENT_ARGS[@]+"${CLIENT_ARGS[@]}"}
}

show_status() {
  echo -n "skills:  "
  skill_action status
  if [[ "$SKILL_SCOPE" != "--dispatch-only" ]]; then
    echo -n "hooks:   "
    "$PYTHON_BIN" -IB "$REPO/scripts/hooks.py" status ${CLIENT_ARGS[@]+"${CLIENT_ARGS[@]}"}
  fi
}

bridge_version() {
  "$PYTHON_BIN" -IB -c 'import sys; sys.path.insert(0, sys.argv[1]); from ai_bridge import __version__; print(__version__)' "$REPO/src"
}

# Serialize mutating install/uninstall/rollback per (HOME, client, component) so
# a failing installer can never undo a concurrent process's successful install.
if [[ "$MODE" != "status" && "${_AI_BRIDGE_INSTALL_LOCKED:-}" != "1" ]]; then
  exec "$PYTHON_BIN" -IB - "$REPO/install.sh" "$CLIENT" "$ENABLE_SKILL" "$ENABLE_HOOKS" "$INSTALL_PIP" ${ORIG_ARGS[@]+"${ORIG_ARGS[@]}"} <<'PY'
import fcntl, hashlib, os, stat, subprocess, sys, time
from pathlib import Path

os.umask(0o077)
script_path, client = sys.argv[1:3]
enable_skill = sys.argv[3] == "1"
enable_hooks = sys.argv[4] == "1"
install_pip = sys.argv[5] == "1"
orig_args = sys.argv[6:]

home = Path.home().resolve()
uid = os.getuid()
lock_root = Path("/tmp").resolve() / f".ai-bridge-locks-{uid}"
try:
    lock_root.mkdir(mode=0o700, exist_ok=True)
    st = lock_root.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid or stat.S_IMODE(st.st_mode) != 0o700:
        raise OSError("untrusted lock dir")
except OSError:
    lock_root = home / ".ai-bridge-locks"
    lock_root.mkdir(mode=0o700, exist_ok=True)
    st = lock_root.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid or stat.S_IMODE(st.st_mode) != 0o700:
        raise SystemExit("Error: could not create trusted installer lock directory.")

clients = [client] if client else ["antigravity", "codex"]
comps = (["skills"] if enable_skill else []) + (["hooks"] if enable_hooks else [])
keys = [f"{c}-{comp}" for c in clients for comp in comps]
# Both clients share the CLI package. Serialize pip even when selected components differ.
if install_pip or not keys:
    keys.append("pip")
keys.sort()
try:
    hst = os.stat(home)
    home_identity = f"dev:{hst.st_dev}:ino:{hst.st_ino}"
except OSError:
    home_identity = f"path:{home}"
home_tag = hashlib.sha256(home_identity.encode("utf-8")).hexdigest()[:24]
timeout_s = float(os.environ.get("AI_BRIDGE_INSTALL_LOCK_TIMEOUT", "1.0"))
deadline = time.monotonic() + max(0.0, timeout_s)

fds = []
try:
    for key in keys:
        lf = lock_root / f"{home_tag}-{key}.lock"
        fd = os.open(lf, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        fds.append(fd)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise SystemExit("Error: another AI Bridge install/uninstall is already in progress; retry after it completes.")
                time.sleep(0.025)
    env = dict(os.environ)
    env["_AI_BRIDGE_INSTALL_LOCKED"] = "1"
    proc = subprocess.run(["bash", script_path, *orig_args], env=env, stdin=subprocess.DEVNULL)
    raise SystemExit(proc.returncode)
finally:
    for fd in reversed(fds):
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass
PY
fi

case "$MODE" in
  status)
    echo "version: $(bridge_version)"
    show_status
    exit 0
    ;;
  uninstall)
    if ((ENABLE_HOOKS)); then
      echo -n "hooks:   "
      "$PYTHON_BIN" -IB "$REPO/scripts/hooks.py" disable ${CLIENT_ARGS[@]+"${CLIENT_ARGS[@]}"}
    fi
    echo -n "skills:  "
    skill_action disable
    exit 0
    ;;
esac

if ((ENABLE_HOOKS)); then
  if [[ "$(uname -s)" == "Linux" && -z "${AI_BRIDGE_HOOK_PYTHON:-}" ]]; then
    check_python /usr/bin/python3 "system /usr/bin/python3 (used by prompt hooks)"
  else
    HOOK_PY="$("$PYTHON_BIN" -IB -c 'import sys; sys.path.insert(0, sys.argv[1]); import hooks; print(hooks.HOOK_PYTHON)' "$REPO/scripts")"
    check_python "$HOOK_PY" "hook Python (used by prompt hooks)"
  fi
fi
if ((ENABLE_SKILL)) && [[ "$SKILL_SCOPE" != "--dispatch-only" && ! -x "$REPO/ai-bridge" ]]; then
  echo "Error: $REPO/ai-bridge is not executable." >&2
  exit 1
fi
if ((ENABLE_SKILL)) && [[ "$SKILL_SCOPE" != "--no-dispatch" && "$CLIENT" != "codex" ]]; then
  if [[ ! -f "$REPO/skills/codex-dispatch/SKILL.md" || ! -f "$REPO/scripts/dispatch.py" ]]; then
    echo "Error: Dispatch skill or CLI missing. Check the checkout or use --no-dispatch." >&2
    exit 1
  fi
fi
if ((INSTALL_PIP)); then
  if ! "$PYTHON_BIN" -m pip --version >/dev/null 2>&1; then
    echo "Error: $PYTHON_BIN -m pip is not available." >&2
    exit 1
  fi
fi

# Preflight status checks BEFORE mutating anything
PRE_SKILL_JSON="{}"
if ((ENABLE_SKILL)); then
  PRE_SKILL_JSON="$(skill_action status)"
  "$PYTHON_BIN" -IB - "$PRE_SKILL_JSON" <<'PY'
import json, sys
st = json.loads(sys.argv[1])
bad = {k: v for k, v in st.items() if v in ("conflict", "broken")}
if bad:
    raise SystemExit(f"Error: skill preflight conflict/broken detected: {bad}; nothing modified.")
PY
fi

PRE_HOOK_JSON="{}"
if ((ENABLE_HOOKS)); then
  PRE_HOOK_JSON="$("$PYTHON_BIN" -IB "$REPO/scripts/hooks.py" status ${CLIENT_ARGS[@]+"${CLIENT_ARGS[@]}"})"
  "$PYTHON_BIN" -IB - "$PRE_HOOK_JSON" <<'PY'
import json, sys
st = json.loads(sys.argv[1])
bad = {k: v for k, v in st.items() if v == "conflict"}
if bad:
    raise SystemExit(f"Error: hook preflight conflict detected: {bad}; nothing modified.")
PY
fi

# Directory for paired pre/post hook snapshots written directly by hooks.py
BACKUP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/.ai-bridge-install-XXXXXX")"
cleanup_backup() {
  rm -rf "$BACKUP_DIR"
}
trap cleanup_backup EXIT

TARGET_CLIENTS=()
if [[ -n "$CLIENT" ]]; then
  TARGET_CLIENTS=("$CLIENT")
else
  TARGET_CLIENTS=("codex" "antigravity")
fi

SKILLS_MODIFIED=0
HOOKS_MODIFIED=0

rollback() {
  local rc="${1:-1}"
  if ((rc == 0)); then
    rc=1
  fi
  set +e
  if ((HOOKS_MODIFIED)); then
    "$PYTHON_BIN" -IB - "$REPO/scripts" "$BACKUP_DIR" "${TARGET_CLIENTS[@]}" <<'PY'
import base64, json, os, sys
from pathlib import Path

os.umask(0o077)
scripts_dir, backup_dir, clients = sys.argv[1], Path(sys.argv[2]), sys.argv[3:]
sys.path.insert(0, scripts_dir)
import hooks

home = Path.home().resolve()
for client in clients:
    snap_path = backup_dir / f"{client}.snapshot.json"
    if not snap_path.is_file():
        continue
    try:
        snap = json.loads(snap_path.read_text(encoding="utf-8"))
        pre_bytes = None if snap["pre_b64"] is None else base64.b64decode(snap["pre_b64"])
        pre_mode = int(snap["pre_mode"])
        post_bytes = base64.b64decode(snap["post_b64"])
        pre_state = str(snap.get("pre_state") or "")
        added_keys = snap.get("added_keys")
        if not isinstance(added_keys, list):
            added_keys = [client] if pre_state == "absent" else []
    except (OSError, ValueError, KeyError, TypeError):
        print(f"Warning: could not read hook rollback snapshot for {client}; preserving current file.", file=sys.stderr)
        continue
    hp = home / hooks.FILES[client]
    try:
        cur = hooks._read(hp)
    except (OSError, ValueError):
        print(f"Warning: {hp} could not be verified during rollback; preserving current file.", file=sys.stderr)
        continue
    if cur == (post_bytes, pre_mode):
        try:
            hooks._write(hp, cur, (pre_bytes, pre_mode))
            continue
        except (OSError, ValueError):
            pass
    if added_keys:
        try:
            hooks.rollback_added(home, client, added_keys)
        except (OSError, ValueError, RuntimeError):
            print(f"Warning: {hp} was modified concurrently and could not be safely rolled back; please review manually.", file=sys.stderr)
    else:
        print(f"Warning: {hp} was modified concurrently during installation; preserving concurrent edits.", file=sys.stderr)
PY
  fi
  if ((SKILLS_MODIFIED)); then
    "$PYTHON_BIN" -IB - "$REPO" "$BACKUP_DIR" <<'PY'
import os, sys
from pathlib import Path

os.umask(0o077)
repo, backup_dir = Path(sys.argv[1]), Path(sys.argv[2])
sys.path.insert(0, str(repo / "scripts"))
sys.path.insert(0, str(repo / "src"))
import skill

skill.rollback_skill_snapshots(Path.home(), backup_dir, repo=repo)
PY
  fi
  echo "Error: installation failed; rolled back partial changes." >&2
  exit "$rc"
}

echo "AI Bridge $(bridge_version) ($REPO)"

if ((ENABLE_SKILL)); then
  echo -n "skills:  "
  step_rc=0
  AI_BRIDGE_SKILL_SNAPSHOT_DIR="$BACKUP_DIR" skill_action enable || step_rc=$?
  if ((step_rc != 0)); then
    rollback "$step_rc"
  fi
  SKILLS_MODIFIED=1
fi

if ((ENABLE_HOOKS)); then
  echo -n "hooks:   "
  step_rc=0
  AI_BRIDGE_HOOK_SNAPSHOT_DIR="$BACKUP_DIR" "$PYTHON_BIN" -IB "$REPO/scripts/hooks.py" enable ${CLIENT_ARGS[@]+"${CLIENT_ARGS[@]}"} || step_rc=$?
  if ((step_rc != 0)); then
    rollback "$step_rc"
  fi
  HOOKS_MODIFIED=1
fi

if ((INSTALL_PIP)); then
  step_rc=0
  "$PYTHON_BIN" -m pip install --no-deps "$REPO" || step_rc=$?
  if ((step_rc != 0)); then
    rollback "$step_rc"
  fi
fi

echo ""
echo "Status:"
show_status

if [[ "$SKILL_SCOPE" == "--dispatch-only" ]]; then
  echo "Antigravity's codex-dispatch skill is enabled. No tasks started."
  echo "See $REPO/docs/dispatch.md or $REPO/docs/dispatch.zh-CN.md"
  exit 0
fi

if [[ "$(uname -s)" == "Darwin" ]]; then
  if ! "$PYTHON_BIN" -IB -c '
import sys
if sys.version_info >= (3, 14):
    raise SystemExit(0)
sys.path.insert(0, sys.argv[1])
from ai_bridge.adapters import zstd_compat
try:
    zstd_compat._library()
except OSError:
    raise SystemExit(1)
' "$REPO/src" >/dev/null 2>&1; then
    echo ""
    echo "Note: libzstd not found; run 'brew install zstd' (or use Python 3.14+) to read archived Codex .jsonl.zst pages."
  fi
fi

echo
echo "Next steps"
if ((ENABLE_HOOKS)); then
  case "$CLIENT" in
    codex) target="Codex" ;;
    antigravity) target="Antigravity" ;;
    *) target="both clients" ;;
  esac
  echo "In $target, review the prompt hook and trust it only if you recognize the command."
fi
printf -v bridge_cli '%q' "$REPO/ai-bridge"
cat <<EOF
For a new pair, choose an unused project name in place of demo.
In each intended main chat, ask the assistant to run
  $bridge_cli bind demo --future-only
Without --future-only, a new eligible pair also shares history and worker lookup.
Check pairing status with
  $bridge_cli -p demo status
EOF
if ((ENABLE_SKILL)) && [[ -z "$SKILL_SCOPE" && "$CLIENT" != "codex" ]]; then
  echo "Dispatch is available. No tasks started. See $REPO/docs/dispatch.md or $REPO/docs/dispatch.zh-CN.md"
fi
