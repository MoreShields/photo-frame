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


def package(folder, version, key, previous=None):
    system = previous["os"] if previous else version
    if previous and version <= previous["app"]:
        raise ValueError("version must increase")
    portal, root, uki = update.names(version, system)
    hashes = {}
    for file in (portal, root, uki):
        if previous and file != portal:
            hashes[file] = previous["sha256"][file]
        else:
            path = folder / file
            if not 0 < path.stat().st_size < 2**31:
                raise ValueError(f"invalid asset size: {file}")
            with path.open("rb") as stream:
                hashes[file] = hashlib.file_digest(stream, "sha256").hexdigest()
    release = {"format": "frame-x86_64-v1", "app": version, "os": system, "sha256": hashes}
    (folder / "frame.signed").write_bytes(sign(release, key))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("version")
    parser.add_argument("key", type=Path)
    parser.add_argument("--previous", type=Path)
    args = parser.parse_args()
    previous = update.verify(args.previous.read_bytes()) if args.previous else None
    package(args.folder, args.version, args.key, previous)
