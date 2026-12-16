"""Package a clean public build for GitHub Releases. Run from the workflow."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "mkosi.profiles/disk/mkosi.extra/usr/lib/frame-os"))
import update


def sign(release, key):
    body = json.dumps(release, sort_keys=True).encode()
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "manifest"
        path.write_bytes(body)
        signature = subprocess.check_output(["openssl", "pkeyutl", "-sign", "-inkey", key,
                                             "-rawin", "-in", path])
    data = signature + body
    update.verify(data)
    return data


def package(folder, version, key, kind, previous=None):
    if kind not in ("app", "os", "full"):
        raise ValueError("unknown release kind")
    if previous is None and kind != "full":
        raise ValueError("a component release needs a signed baseline")
    if previous and version <= max(previous["app"], previous["os"]):
        raise ValueError("version must increase")
    app = previous["app"] if kind == "os" else version
    system = previous["os"] if kind == "app" else version
    hashes = {}
    for file in update.names(app, system):
        # Previous manifests were signature-checked before this call. Never
        # substitute a locally rebuilt file for an already published version.
        if previous and file in previous["sha256"]:
            hashes[file] = previous["sha256"][file]
            continue
        path = folder / file
        if not 0 < path.stat().st_size < 2**31:
            raise ValueError(f"invalid asset size: {file}")
        with path.open("rb") as stream:
            hashes[file] = hashlib.file_digest(stream, "sha256").hexdigest()
    release = {"format": "frame-x86_64-v1", "app": app, "os": system, "sha256": hashes}
    (folder / "frame.signed").write_bytes(sign(release, key))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("version")
    parser.add_argument("key", type=Path)
    parser.add_argument("--kind", required=True, choices=("app", "os", "full"))
    parser.add_argument("--previous", type=Path)
    args = parser.parse_args()
    previous = update.verify(args.previous.read_bytes()) if args.previous else None
    package(args.folder, args.version, args.key, args.kind, previous)
