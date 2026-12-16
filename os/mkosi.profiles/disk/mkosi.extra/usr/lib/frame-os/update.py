"""Root-side frame updater. Only fixed commands cross the portal socket."""
import hashlib
import json
import os
from pathlib import Path
import platform
import random
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import traceback

LIB = Path(__file__).resolve().parent
STATE = Path("/var/lib/frame-update")
STAGE = STATE / "stage"
PENDING = STATE / "pending"
SOCKET = Path("/run/frame-update.sock")
BASE = "https://github.com/MoreShields/photo-frame/releases"
VERSION = r"[0-9]{8}\.[0-9]{6}"


def run(*args, cwd=None):
    subprocess.run(args, cwd=cwd, check=True)


def names(app, system):
    return (f"photo-frame-app_{app}.raw.xz", f"photo-frame_{system}.root.raw.xz",
            f"photo-frame_{system}.efi")


def verify(data):
    # One atomic asset: fixed-length Ed25519 signature followed by signed JSON.
    with tempfile.TemporaryDirectory() as tmp:
        sig, body = Path(tmp) / "sig", Path(tmp) / "body"
        sig.write_bytes(data[:64])
        body.write_bytes(data[64:])
        run("openssl", "pkeyutl", "-verify", "-pubin", "-inkey", LIB / "release.pub",
            "-rawin", "-in", body, "-sigfile", sig)
    release = json.loads(data[64:])
    app, system = release["app"], release["os"]
    if (release["format"] != "frame-x86_64-v1" or not re.fullmatch(VERSION, app)
            or not re.fullmatch(VERSION, system) or system > app
            or set(release["sha256"]) != set(names(app, system))
            or not all(re.fullmatch("[a-f0-9]{64}", h) for h in release["sha256"].values())):
        raise ValueError("invalid release")
    return release


def fetch(url, path, limit, timeout):
    run("curl", "-q", "-fsSL", "--proto", "=https", "--max-filesize", str(limit),
        "--connect-timeout", "15", "--max-time", str(timeout), "-o", path, url)


def installed():
    system = platform.freedesktop_os_release()["IMAGE_VERSION"]
    ext = Path("/usr/lib/extension-release.d/extension-release.photo-frame-app")
    app = next(line.split("=", 1)[1].strip('"') for line in ext.read_text().splitlines()
               if line.startswith("SYSEXT_VERSION_ID="))
    if not all(re.fullmatch(VERSION, v) for v in (app, system)):
        raise ValueError("unsupported local build version")
    return app, system


def plan(release, current):
    app, system = current
    # Newer local/SSH builds must never be replaced with older payloads.
    if release["app"] < app:
        return []
    portal, root, uki = names(release["app"], release["os"])
    files = [(release["app"], portal)] if release["app"] > app else []
    if release["os"] > system:
        files.extend([(release["os"], root), (release["os"], uki)])
    return files


def preserve_access():
    # Local installation images supply the keys. Public roots only read /var.
    target = Path("/var/lib/frame-ssh")
    (target / "root").mkdir(parents=True, exist_ok=True, mode=0o700)
    for src, dst in [(Path("/etc/ssh/ssh_host_ed25519_key"), target / "ssh_host_ed25519_key"),
                     (Path("/root/.ssh/authorized_keys"), target / "root/authorized_keys")]:
        if src.is_file():
            shutil.copyfile(src, dst)
            dst.chmod(0o600)
        if not dst.stat().st_size:
            raise ValueError("missing operator access")


def apply(version, step):
    run("sh", LIB / "apply", version, step, cwd=STAGE)


def activate(release):
    if release["app"] <= installed()[0]:
        return
    file = names(release["app"], release["os"])[0]
    (STAGE / "checks").write_text(f'{release["sha256"][file]}  {file}\n')
    shutil.copy(LIB / "app/10-app.transfer", STAGE)
    link = Path("/var/lib/extensions/photo-frame-app.raw")
    previous = link.readlink()
    try:
        apply(release["app"], "app")
    except Exception:
        # Keep the portal reachable after a bad extension or failed health probe.
        saved = link.with_suffix(".rollback")
        saved.unlink(missing_ok=True)
        saved.symlink_to(previous)
        saved.replace(link)
        # sysupdate must import this version anew on a retry.
        failed = Path("/var/lib/extensions.d") / f'photo-frame-app_{release["app"]}.raw'
        failed.unlink(missing_ok=True)
        run("systemd-sysext", "refresh")
        run("systemctl", "daemon-reload")
        run("systemctl", "restart", "photo-frame", "frame-display")
        raise


def install(data):
    release = verify(data)
    current = installed()
    files = plan(release, current)
    if not files:
        return
    shutil.rmtree(STAGE, ignore_errors=True)
    STAGE.mkdir()
    checks = []
    for version, file in files:
        path = STAGE / file
        fetch(f"{BASE}/download/v{version}/{file}", path, 2**31 - 1, 1800)
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest != release["sha256"][file]:
            raise ValueError("download checksum mismatch")
        checks.append(f"{digest}  {file}\n")
    if release["os"] > current[1]:
        preserve_access()
        shutil.copytree(LIB / "os", STAGE / "os")
        (STAGE / "checks").write_text("".join(checks))
        (STAGE / "manifest").write_bytes(data)
        apply(release["os"], "stage")
        (STAGE / "manifest").replace(PENDING)
        run("systemctl", "reboot", "--no-block")
    else:
        activate(release)


def resume():
    release = verify(PENDING.read_bytes())
    # A fallback boot must leave the old portal selected.
    for _ in range(90):
        if installed()[1] != release["os"]:
            raise RuntimeError("OS rolled back")
        if Path(f'/boot/EFI/Linux/photo-frame_{release["os"]}.efi').exists():
            apply(release["os"], "booted")
            activate(release)
            return
        time.sleep(2)
    raise RuntimeError("boot was not confirmed")


class Updater:
    def __init__(self):
        self.state = "idle"
        self.offer = None
        self.next_check = time.monotonic() + random.uniform(30, 120)
        self.lock = threading.Lock()

    def work(self, action):
        try:
            if action == "check":
                path = STATE / "latest"
                fetch(f"{BASE}/latest/download/frame.signed", path, 8192, 45)
                data = path.read_bytes()
                self.offer = data if plan(verify(data), installed()) else None
            elif action == "resume":
                try:
                    resume()
                finally:
                    PENDING.unlink(missing_ok=True)
            else:
                install(self.offer)
                self.offer = None
            result = "installing" if PENDING.exists() else "available" if self.offer else "current"
        except Exception:
            traceback.print_exc()
            result = "check_failed" if action == "check" else "install_failed"
        finally:
            if not PENDING.exists():
                shutil.rmtree(STAGE, ignore_errors=True)
        with self.lock:
            self.state = result
            self.next_check = time.monotonic() + (900 if result == "check_failed" else 21600) + random.uniform(0, 300)

    def request(self, action):
        with self.lock:
            if self.state not in ("checking", "installing"):
                if action == "check" or action == "resume" or (action == "install" and self.state == "available"):
                    self.state = "checking" if action == "check" else "installing"
                    threading.Thread(target=self.work, args=(action,), daemon=True).start()
            return self.state


def serve():
    updater = Updater()
    if PENDING.exists():
        updater.request("resume")
    SOCKET.unlink(missing_ok=True)
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as server:
        server.bind(str(SOCKET))
        shutil.chown(SOCKET, group="photo-frame")
        SOCKET.chmod(0o660)
        server.listen(8)
        server.settimeout(3)
        while True:
            if time.monotonic() >= updater.next_check:
                updater.request("check")
            try:
                conn, _ = server.accept()
                with conn:
                    conn.settimeout(2)
                    action = conn.recv(64)
                    if action in (b"check", b"install", b"status"):
                        conn.sendall(updater.request(action.decode()).encode())
            except (TimeoutError, ConnectionError):
                pass


if __name__ == "__main__":
    serve()
