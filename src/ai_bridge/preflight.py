"""Validate the read-only metadata copies already needed by this operation."""
from functools import partial, wraps

from .adapters.snapshot import IncompatibleLayout, check_metadata
from .compatibility import validate


def guarded(function):
    @wraps(function)
    def run(args, *more, **kwargs):
        action = getattr(args, "project_action", args.action)
        changed = set()
        cached = getattr(args, "cached", False)
        check = None if action == "doctor" else partial(validate, action=action, changed=changed)
        try:
            with check_metadata(check, cached=cached):
                result = function(args, *more, **kwargs)
        except IncompatibleLayout:
            label = "、".join(sorted(changed)) or "客户端"
            raise ValueError(f"无法核验 {label} 原生库的归属或历史边界，请运行 doctor --probe") from None
        if changed and isinstance(result, dict) and not cached:
            label = "、".join(sorted(changed))
            # Keep the compatibility warning visible even if a large result is
            # clipped by the terminal. Preserve any final completion marker.
            result = {"compatibility_hint": f"{label} 原生库结构有变化或不可用，请核对 doctor --probe。", **result}
        return result

    return run
