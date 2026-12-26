"""Explicit command syntax only. The assistant interprets the task after a prefix."""
import re
from typing import NamedTuple


class Command(NamedTuple):
    action: str
    target: str = "peer"
    count: int | None = None
    before_compact: bool = False
    pure: bool = True


_SYNC = ("[同步]", "【同步】", "[接续]", "【接续】")
_INDEPENDENT = ("[独立]", "【独立】")
_LEGACY_REMEMBER = ("[记住]", "【记住】")
_RESTORE = ("[恢复]", "【恢复】")
_PHRASES = ("接着另一端继续", "接着那边继续", "接着对端继续", "接着另一端上次的进度做",
            "接着另一端刚才的进度继续", "接着另一端刚才的工作继续")
_SHORT = re.compile(r"#tb(?=$|[\s，,。:：])")
_DIGITS = "一二三四五六七八九"
_COUNTS = {word: n for n, word in enumerate(
    [*_DIGITS, "十", *("十" + d for d in _DIGITS), "二十"], 1)}
_COUNTS["两"] = 2
_NUMBER = r"(?:[+-]?\d+(?:\.\d+)?|[零〇一二两三四五六七八九十百千]+|[Nn])"
_RECENT = re.compile(rf"最近\s*({_NUMBER})\s*(轮|条)?")
_FILL = re.compile(rf"补读\s*(?:(?:上次省略的\s*)?({_NUMBER})\s*轮|(全部))?")
_RECOVERY = re.compile(rf"(本端|对端|压缩前|项目记忆|记忆)?\s*(?:最近)?\s*(?:({_NUMBER})\s*(?:轮|条)?)?")
_TARGET = {None: "peer", "对端": "peer", "本端": "local", "压缩前": "local",
           "项目记忆": "memory", "记忆": "memory"}


def compact_note(text):
    """Only the literal user suffix. Never interpret a nested sync command."""
    if not text.startswith("/compact"):
        return None
    head, *rest = text.split(None, 1)
    if head == "/compact":
        return rest[0].strip() if rest else ""


def excludes_turn(text):
    """A private input excludes its entire turn, even if the body cannot be displayed."""
    if not isinstance(text, str):
        return False
    text = text.lstrip()
    if text.startswith("/compact"):
        text = compact_note(text) or text
    return text.startswith(_INDEPENDENT + _LEGACY_REMEMBER)


def _count(number):
    if not number or number.startswith(("0", "０")):
        return None
    n = int(number) if len(number) <= 2 and number.isdecimal() else _COUNTS.get(number)
    return n if n and 1 <= n <= 20 else None


def normalized(text, client):
    """Codex may escape the shortcut in just one of the hook and rollout."""
    if client == "codex" and text.startswith("\\#tb") and _SHORT.match(text, 1):
        return text[1:]
    return text


def parse(text: str, client: str | None = None, *, transcript=False) -> Command | None:
    """Keep literal controls separate from free text, including on reverse sync."""
    text = normalized(text.strip(), client)
    if transcript and client == "antigravity" and compact_note(text) is not None:
        return Command("compact")
    if text.startswith(_INDEPENDENT):
        return Command("independent")
    old_view = transcript and text.startswith(_RESTORE)
    if text.startswith(_SYNC) or old_view:
        rest = text[4:]
    elif _SHORT.match(text):
        rest = text[3:]
    elif text.startswith("接着"):
        peer = "Antigravity" if client == "codex" else "Codex"
        for phrase in (*_PHRASES, f"接着 {peer} 继续", f"接着 {peer} 刚才的工作继续"):
            if text.startswith(phrase) and (text == phrase or text[len(phrase)] in "，,。 \t\n"):
                rest = text[len(phrase):]
                break
        else:
            return None
    else:
        return None
    # A fixed selector must occupy the entire first field. Never look inside
    # a task, infer intent from a verb, or reinterpret a number in pasted data.
    body = rest.strip(" \t\r\n，,。：:？！?!；;.")
    head, _, task = body.replace(",", "，", 1).partition("，")
    head, pure = head.strip(), not task.strip()
    if head == "重读" or old_view and head in ("上次", "上次同步"):
        return Command("recover", "last", pure=pure)
    if old_view:
        if not (m := _RECOVERY.fullmatch(head)):
            return None
        n = _count(m[2])
        if m[2] and (not n or _TARGET[m[1]] == "memory"):
            return Command("invalid") if pure else None
        return Command("recover", _TARGET[m[1]], n, m[1] == "压缩前", pure)
    if m := _RECENT.fullmatch(head):
        if (n := _count(m[1])) and m[2]:
            return Command("recover", count=n, pure=pure)
        return Command("invalid") if transcript and pure else None
    if m := _FILL.fullmatch(head):
        if m[1] and not _count(m[1]):
            return Command("invalid", "fill", pure=pure)
        return Command("fill", "all" if m[2] else "peer", _count(m[1]), pure=pure)
    return Command("sync", pure=not body)
