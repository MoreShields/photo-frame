"""Exercise the app selection at boot in a temporary /var/lib."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "mkosi.profiles/disk/mkosi.extra/usr/lib/frame-os/app-link"
OLD = "photo-frame-app_20261210.120000.raw"
NEW = "photo-frame-app_20261211.120000.raw"
BAD = "photo-frame-app_20261212.120000.raw"
PARTIAL = ".#sysupdatephoto-frame-app_20261213.120000.raw0123456789abcdef"


class AppLink(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        for name in ("bin", "extensions", "extensions.d"):
            (self.folder / name).mkdir()
        # Only a file that contains "valid" is a valid image.
        dissect = self.folder / "bin/systemd-dissect"
        dissect.write_text('#!/bin/sh\n[ "$1" = --validate ] && grep -qx valid "$2"\n')
        dissect.chmod(0o755)
        self.link = self.folder / "extensions/photo-frame-app.raw"

    def add(self, *files, data="valid\n"):
        for name in files:
            (self.folder / "extensions.d" / name).write_text(data)

    def select(self):
        path = f'{self.folder / "bin"}:{os.environ["PATH"]}'
        return subprocess.run([SCRIPT], cwd=self.folder, env={**os.environ, "PATH": path},
                              capture_output=True).returncode

    def test_newest_valid_payload(self):
        self.add(OLD, NEW, PARTIAL)
        self.add(BAD, data="damaged\n")
        self.assertEqual(self.select(), 0)
        self.assertEqual(str(self.link.readlink()), f"../extensions.d/{NEW}")
        self.assertEqual(self.link.read_text(), "valid\n")

    def test_dangling_link(self):
        self.add(OLD)
        self.link.symlink_to(f"../extensions.d/{NEW}")
        self.assertEqual(self.select(), 0)
        self.assertEqual(str(self.link.readlink()), f"../extensions.d/{OLD}")

    def test_valid_link_is_kept(self):
        self.add(OLD, NEW)
        self.link.symlink_to(f"../extensions.d/{OLD}")
        self.assertEqual(self.select(), 0)
        self.assertEqual(str(self.link.readlink()), f"../extensions.d/{OLD}")

    def test_no_valid_payload(self):
        self.add(PARTIAL)
        self.add(BAD, data="damaged\n")
        self.assertNotEqual(self.select(), 0)
        self.assertFalse(self.link.is_symlink())
