"""Numbered quotations from visible batches. No model, generated claims or index."""
import re

from .privacy import clip

WINDOW = 72
# Favor explicit changes over generic status words. These patterns only
# select a passage. They never change authorization, routing or delivery.
_CLUES = (
    re.compile(r"更正|修正为|作废|撤回|改为|已推翻|"
               r"\b(?:correction|superseded|reverted|cancelled)\b", re.I),
    re.compile(r"已确定|已决定|已(?:正式)?上线|正式(?:部署|生效|上线)|未上线|未发布|"
               r"尚未(?:执行|修改|启动|发布)|(?<!\d)\d{1,12}\s{0,4}项.{0,9}通过|"
               r"\b(?:decided|deployed|confirmed|not yet)\b", re.I),
    re.compile(r"结论|已通过|未通过|失败|已完成|限制|(?<!\d)\d{1,12}(?:[./:]\d|\s{0,3}%)|\b(?:failed|passed)\b", re.I),
)


def anchor(text):
    for weight, pattern in zip((4, 3, 1), _CLUES):
        if found := pattern.search(text):
            # A later correction in the same reply takes priority.
            if weight == 4:
                for newer in pattern.finditer(text, found.end()):
                    found = newer
            return weight, found.start()
    return 1, 0


def _quote(text, pos, size):
    """Quote contiguous text with nearby qualifiers, folding whitespace only."""
    if size <= 0:
        return ""
    if len(text) <= size and len(text.encode()) <= size:
        return " ".join(text.split())
    before = text[max(0, pos-size):pos]
    phrase = re.split(r"[\n。！？]", before)[-1].encode()
    # Prefer the whole start of a phrase to a slice through a short identifier.
    room = min(44, size//2)
    prefix = phrase[-room:].decode(errors="ignore")
    return clip(" ".join((prefix + text[pos:pos+size]).split()), size).strip()


def _compact(passage, budget):
    """Leave room for markup and JSON escaping when a full outline did not fit."""
    for i, char in enumerate(passage):
        budget -= 6 if char in '<>&"\x60\\' else len(char.encode())
        if budget < 0:
            return passage[:i]
    return passage


def middle(text, part, position):
    """A clue does not close the middle gap. Fill still returns every missing character."""
    left = len(part["text"])
    right = left + part["omitted_middle_chars"]
    weight, pos = position
    if weight > 1 and left <= pos < right:
        start = max(left, pos-48)
        return _quote(text[start:min(right, pos+128)], pos-start, 128)


def outline(batches, start, *, compact=False, detail=False):
    """Number relative to the original verified range, across directory pages."""
    items = []
    window = 32 if detail else WINDOW
    for i, batch in enumerate(batches[start-1:start-1+window], start):
        # The last visible reply can be provisional. Never use a tool result.
        answer = batch.answers[-1].text
        weight, pos = anchor(answer)
        items.append((i, batch.request.text, answer, weight, pos))
    if not items:
        return []
    same = not detail and len(items) > 1 and items[0][3] == 1 and all(a == items[0][2] for _, _, a, _, _ in items)
    length = len(items)
    room = min(182, (2300 if compact else 4096) // length - 14)
    qsize = 64 if detail else max(8, min(60, room if same else room // 3))
    share = max(0, room - qsize)
    cost = sum(weight for _, _, _, weight, _ in items)
    # Keep the qualifier or value next to a decision when shrinking a long
    # directory. Bound this floor across all such quotations, even if every
    # reply contains a correction. The caller checks the final wire size.
    priorities = sum(weight > 1 for _, _, _, weight, _ in items)
    minimum = min(64, 960 // max(1, priorities)) if compact else 0
    rows = []
    for i, q, a, weight, pos in items:
        qweight, qpos = anchor(q) if len(q.encode()) > qsize else (1, 0)
        query = _quote(q, qpos if qweight > 1 else 0, qsize)
        row = [i, _compact(query, qsize) if compact else query]
        if not same:
            limit = 140 if detail else min(160, share * length * weight // cost)
            if weight > 1:
                limit = max(limit, minimum)
            passage = _quote(a, pos, limit)
            row.append(_compact(passage, limit) if compact else passage)
            if detail and pos and not a.startswith(passage):
                # The leading context and a later change remain separate quotes.
                row.append(_quote(a, 0, 90))
        rows.append(row)
    return rows
