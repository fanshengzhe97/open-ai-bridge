"""Exercise both checkouts with the same authored text and actual hook serializers."""
import json
from pathlib import Path
import runpy
import subprocess
import sys
from tempfile import TemporaryDirectory


def samples():
    # Import the release under test in its own process. Keep this scenario
    # generator identical on both sides, even if the old suite was different.
    sys.path[:0] = [str(Path.cwd()), str(Path.cwd() / "src")]
    from tests.test_fill import FillTests

    for receiver in ("codex", "antigravity"):
        for length in (156, 5772, 6785, 7126, 9800, 12612, 21004):
            for count in ((0, 1, 4, 6, 7) if receiver == "codex" else (0,)):
                fixture = FillTests()
                try:
                    fixture.setUp()
                    f = fixture.f
                    q = "复核最终结论"
                    units, remainder = divmod(length - 12, 6)
                    answer = "首段" + "依据" * units + "x" * remainder + "末段"
                    assert len(answer.encode()) == length
                    updates = []
                    if receiver == "codex":
                        f.ag("question", q)
                        stages = "".join(f"阶段{i:04}" for i in range(252))
                        for n in range(count):
                            updates.append(stages[n*len(stages)//count:(n+1)*len(stages)//count])
                            f.ag("reply", updates[-1])
                        f.ag("reply", answer)
                    else:
                        f.turn(q, answer)
                    out, wire = fixture.send("【同步】核对结果", receiver)
                    row = out["turns"][-1]
                    last = row["answers"][-1]
                    tail = last.get("tail", "")
                    assert row["request"]["text"] == q
                    assert answer.startswith(last["text"]) and answer.endswith(tail)
                    cap = 8192 if length <= 7126 else 12288 if length == 9800 else 16384
                    full = last["text"] == answer
                    whole = [p["text"] for p in row["answers"]] == [*updates, answer]
                    assert 0 < len(wire.encode()) <= min(16384, cap + (1536 if whole and count else 0))
                    shown = len((last["text"] + tail).encode())
                    ref = "expand_ref" in last if receiver == "codex" else "expand_ref=" in wire
                    assert full or (shown < len(answer.encode()) and ref)
                    key = f"{receiver}/{length}/{count}"
                    yield key, dict(complete=full, whole=whole, shown=shown, wire=len(wire.encode()),
                                    need_full=length <= 12612)
                finally:
                    fixture.doCleanups()


def waiting():
    # Use the current generator with each checkout's real hooks and bindings.
    module = runpy.run_path(str(Path(__file__).with_name("test_delivery_contract.py")))
    fixture = module["DeliveryContract"]()
    try:
        fixture.setUp()
        fixture.waiting()
        _, again = fixture.sync()
        text = again["injectSteps"][0]["userMessage"]
        return dict(repeats=int("first report" in text), bytes=len(text.encode()),
                    committed=bool(fixture.pair().read))
    finally:
        fixture.doCleanups()


def measure(path):
    with TemporaryDirectory() as home:
        p = subprocess.run([sys.executable, "-IB", str(Path(__file__).resolve()), "--sample"],
                           cwd=path, env={"HOME": home, "PATH": "/usr/bin:/bin"},
                           text=True, stdout=subprocess.PIPE, check=True)
        return json.loads(p.stdout)


def check(new, base):
    for name, report in (("base", base), ("current", new)):
        print(name, "waiting", report["waiting"])
    wait = new["waiting"]
    if wait["repeats"] or wait["committed"] or not 0 < wait["bytes"] <= base["waiting"]["bytes"]:
        raise AssertionError("duplicate, premature confirmation or inflated refresh")
    new, base = new["samples"], base["samples"]
    if new.keys() != base.keys() or not new:
        raise AssertionError("mismatched scenario set")
    failures = []
    for k, after in new.items():
        before = base[k]
        # Never trade a complete answer for a fragment. Keep full answers
        # mandatory on known-fit examples, even with a broken baseline.
        if (before["complete"] or after["need_full"]) and not after["complete"]:
            failures.append((k, "avoidable expansion"))
        if after["shown"] < before["shown"]:
            failures.append((k, "less final text"))
        if before["whole"] and not after["whole"]:
            failures.append((k, "lost a complete stage"))
        extra = 1536 if after["whole"] and not before["whole"] else 0
        if after["shown"] == before["shown"] and after["wire"] > before["wire"] + extra:
            failures.append((k, "more bytes for equivalent coverage"))
    for name, rows in (("base", base), ("current", new)):
        print(name, "cases", len(rows), "complete", sum(r["complete"] for r in rows.values()),
              "whole", sum(r["whole"] for r in rows.values()),
              "avoidable expansions", sum(r["need_full"] and not r["complete"] for r in rows.values()),
              "max bytes", max(r["wire"] for r in rows.values()))
    if failures:
        raise AssertionError(failures)


def public_v1(path):
    # v1.1.0 predates both the delivery fixture and the v3 binding format.
    # Only this known public baseline is eligible for absolute checks alone.
    import tomllib
    base = Path(path)
    return (not (base / "tests/test_fill.py").exists()
            and tomllib.loads((base / "pyproject.toml").read_text())["project"]["version"] == "1.1.0")


if __name__ == "__main__":
    if sys.argv[1:] == ["--sample"]:
        print(json.dumps(dict(samples=dict(samples()), waiting=waiting())))
    else:
        current = measure(Path.cwd())
        previous = sys.argv[1] if sys.argv[1:] else None
        if previous and public_v1(previous):
            print("Public v1.1.0 has no comparable fixtures. Running absolute delivery gates.")
            previous = None
        check(current, measure(previous) if previous else current)
