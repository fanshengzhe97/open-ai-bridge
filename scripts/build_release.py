#!/usr/bin/env python3
"""Build and verify local archives from a reviewed Git tree without publishing."""
import argparse
import gzip
from hashlib import sha256
import io
from pathlib import Path
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import zipfile

ROOT = Path(__file__).resolve().parents[1]


def require(ok, message):
    if not ok:
        raise ValueError(message)


def git(*args):
    return subprocess.check_output(["git", "--no-replace-objects", *args], cwd=ROOT)


def build(out, offline=False):
    ref = git("rev-parse", "HEAD").decode().strip()
    epoch = int(git("show", "-s", "--format=%ct", ref))
    config = tomllib.loads(git("show", ref + ":release-manifest.toml").decode())
    version = config["version"]
    require(re.fullmatch(r"\d+\.\d+\.\d+(rc\d+)?", version), "Bad version")
    stem = "ai-bridge-" + version.replace("rc", "-rc.")
    blobs = {}
    for line in git("ls-tree", "-rz", ref).split(b"\0"):
        if not line:
            continue
        meta, path = line.decode().split("\t", 1)
        mode, kind, oid = meta.split()
        require(mode in ("100644", "100755") and kind == "blob", "Expected regular source")
        require(not path.startswith("/") and ".." not in path.split("/") and "\\" not in path,
                "Invalid release path")
        blobs[path] = (int(mode, 8) & 0o777, oid)
    require(sorted(blobs) == config["files"], "Review manifest against the committed tree")
    require(not os.path.lexists(out), "Use a new output directory")
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        tmp = Path(tmp)
        source, stage = tmp / "source", tmp / "stage"
        stage.mkdir()
        tar = stage / (stem + ".tar.gz")
        zipped = stage / (stem + ".zip")
        with tar.open("wb") as stream, gzip.GzipFile(fileobj=stream, mode="wb", filename="", mtime=epoch) as gz, \
                tarfile.open(fileobj=gz, mode="w") as tf, zipfile.ZipFile(zipped, "w") as zf:
            for path, (mode, oid) in sorted(blobs.items()):
                data = git("cat-file", "blob", oid)
                if path in config.get("reviewed", {}):
                    require(sha256(data).hexdigest() == config["reviewed"][path], "Fixture review expired")
                p = source / path
                p.parent.mkdir(exist_ok=True, parents=True)
                p.write_bytes(data)
                p.chmod(mode)
                name = f"{stem}/{path}"
                ti = tarfile.TarInfo(name)
                ti.size, ti.mtime, ti.mode = len(data), epoch, mode
                tf.addfile(ti, io.BytesIO(data))
                zi = zipfile.ZipInfo(name, time.gmtime(epoch)[:6])
                zi.external_attr = (0o100000 | mode) << 16
                zf.writestr(zi, data, compress_type=zipfile.ZIP_DEFLATED)
        with tarfile.open(tar) as tf, zipfile.ZipFile(zipped) as zf:
            require(tf.getnames() == zf.namelist() == [f"{stem}/{p}" for p in sorted(blobs)], "Archive contents")
            for path, (mode, _) in blobs.items():
                name = f"{stem}/{path}"
                require(tf.extractfile(name).read() == zf.read(name) == (source / path).read_bytes(), "Archive data")
                require(tf.getmember(name).mode == zf.getinfo(name).external_attr >> 16 & 0o777 == mode,
                        "Archive mode")
        env = dict(os.environ, SOURCE_DATE_EPOCH=str(epoch), PIP_DISABLE_PIP_VERSION_CHECK="1")
        cmd = [sys.executable, "-m", "pip", "wheel", "--no-deps", "--wheel-dir", str(stage)]
        if offline:
            cmd += ["--no-index", "--no-build-isolation"]
        # pip records the mode of files in its staging area. Keep it stable
        # across callers without changing the parent process or output directory.
        subprocess.run([*cmd, "."], cwd=source, env=env, check=True, umask=0o077)
        wheel = stage / f"ai_bridge_local-{version}-py3-none-any.whl"
        with zipfile.ZipFile(wheel) as zf:
            expected = {p[4:] for p in blobs if p.startswith("src/") and p.endswith(".py")}
            metadata = f"ai_bridge_local-{version}.dist-info/"
            allowed = {metadata + p for p in ("WHEEL", "METADATA", "top_level.txt", "entry_points.txt",
                                               "licenses/LICENSE", "RECORD")}
            require(set(zf.namelist()) - allowed == expected and len(zf.namelist()) == len(set(zf.namelist())),
                    "Unexpected wheel payload")
            require(zf.read(metadata + "licenses/LICENSE") == (source / "LICENSE").read_bytes(), "License")
            for name in expected:
                require(zf.read(name) == (source / "src" / name).read_bytes(), "Wheel source drift")
        require(set(stage.iterdir()) == {zipped, tar, wheel}, "Unexpected file")
        (stage / "SHA256SUMS").write_text("".join(f"{sha256(p.read_bytes()).hexdigest()}  {p.name}\n"
                                                  for p in sorted(stage.iterdir())), encoding="ascii")
        stage.rename(out)
        print(f"Verified {len(blobs)} files, two source archives and CLI wheel for {version}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("out", type=Path)
    parser.add_argument("--offline", action="store_true", help="Use existing pip/setuptools, no build downloads")
    args = parser.parse_args()
    build(args.out.resolve(), args.offline)
