"""Visibility boundaries for Antigravity JSONL. Never infer ordering from timestamps."""
import re


class Rewind(Exception):
    """The increment no longer extends the active step sequence."""


class Uncertain(Exception):
    """A mixed or malformed step format cannot establish visibility."""


# Invalidate only desktop rows when the handling of system deliveries changes.
_FORMAT = "ag3"


def prefix(limit):
    return f"{_FORMAT}:{limit if limit is not None else '-'}:"


def resumable(guard, limit):
    """Resume a monotone prefix only if every earlier step was in range."""
    match = re.fullmatch(_FORMAT + r":(-|\d+):(start|plain|\d+):([0-9a-f]{64})", guard or "")
    if not match or (match[1] == "-") != (limit is None):
        return None
    last = match[2]
    if last.isdigit() and limit is not None and int(last) >= min(limit, int(match[1])):
        return None
    return last, match[3]


def step(record):
    index = record.get("step_index") if record else None
    if type(index) is not int or not 0 <= index < 2**63:
        raise Uncertain
    return index


class Order:
    def __init__(self, limit, last="start"):
        self.limit = limit
        self.last = last

    def include(self, record):
        if record is None or "step_index" not in record:
            if self.limit is not None or self.last.isdigit():
                raise Uncertain
            self.last = "plain"
            return True
        if self.last == "plain":
            raise Uncertain
        number = step(record)
        if self.last.isdigit() and number <= int(self.last):
            raise Rewind
        self.last = str(number)
        return self.limit is None or number < self.limit

    def encode(self, digest):
        return f"{prefix(self.limit)}{self.last}:{digest}"


def active_offsets(lines):
    """On a rewind, each lower number replaces the old suffix, even across gaps."""
    original = []
    for pos, _, record in lines:
        number = step(record)
        while original and original[-1][0] >= number:
            original.pop()
        original.append((number, pos))
    return {pos for _, pos in original}
