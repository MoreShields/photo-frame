"""Exercise the release producer and frame together without changing a running OS."""
import hashlib
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import release
from release import update

OLD = "20261210.120000"
FULL = "20261211.120000"
APP = "20261212.120000"


class Updates(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.key = self.folder / "key"
        update.run("openssl", "genpkey", "-algorithm", "ED25519", "-out", self.key)
        update.run("openssl", "pkey", "-in", self.key, "-pubout", "-out", self.folder / "release.pub")
        for name, path in dict(LIB=self.folder, STATE=self.folder, STAGE=self.folder / "stage",
                               PENDING=self.folder / "pending").items():
            p = patch.object(update, name, path)
            p.start()
            self.addCleanup(p.stop)
        for name in update.names(FULL, FULL):
            (self.folder / name).write_text(name)
        release.package(self.folder, FULL, self.key, "full")
        manifest = self.folder / "frame.signed"
        self.full = update.verify(manifest.read_bytes())
        (self.folder / update.names(APP, FULL)[0]).write_text("app")
        release.package(self.folder, APP, self.key, "app", self.full)
        self.data = manifest.read_bytes()
        self.latest = update.verify(self.data)

    def test_catchup_and_no_downgrade(self):
        portal, root, uki = update.names(APP, FULL)
        self.assertEqual(update.plan(self.latest, (OLD, OLD)), [(APP, portal), (FULL, root), (FULL, uki)])
        self.assertEqual(update.plan(self.latest, (FULL, FULL)), [(APP, portal)])
        self.assertEqual(update.plan(self.latest, (APP, FULL)), [])
        self.assertEqual(update.plan(self.full, (APP, FULL)), [])
        self.assertEqual(self.latest["sha256"][root], hashlib.sha256(root.encode()).hexdigest())

    def test_independent_releases(self):
        system = "20261213.120000"
        newer = "20261214.120000"
        portal, root, uki = update.names(APP, system)
        for name in (root, uki):
            (self.folder / name).write_text(name)
        (self.folder / portal).unlink()
        release.package(self.folder, system, self.key, "os", self.latest)
        manifest = self.folder / "frame.signed"
        os_release = update.verify(manifest.read_bytes())
        self.assertEqual(os_release["app"], APP)
        self.assertEqual(os_release["os"], system)
        self.assertEqual(os_release["sha256"][portal], self.latest["sha256"][portal])
        for local in (APP, newer):
            self.assertEqual(update.plan(os_release, (local, FULL)), [(system, root), (system, uki)])
        self.assertEqual(update.plan(os_release, (FULL, newer)), [(APP, portal)])
        self.assertEqual(update.plan(os_release, (newer, newer)), [])
        new_portal = update.names(newer, system)[0]
        (self.folder / new_portal).write_text(new_portal)
        release.package(self.folder, newer, self.key, "app", os_release)
        latest = update.verify(manifest.read_bytes())
        self.assertEqual(update.plan(latest, (APP, system)), [(newer, new_portal)])
        self.assertEqual(update.plan(latest, (APP, FULL)),
                         [(newer, new_portal), (system, root), (system, uki)])
        with self.assertRaisesRegex(ValueError, "increase"):
            release.package(self.folder, system, self.key, "app", os_release)

    def test_component_release_needs_baseline(self):
        for kind in ("app", "os"):
            with self.assertRaisesRegex(ValueError, "baseline"):
                release.package(self.folder, APP, self.key, kind)

    def test_bad_signature(self):
        with self.assertRaises(subprocess.CalledProcessError):
            update.verify(self.data + b" ")

    def test_corrupt_download_never_staged(self):
        with patch.object(update, "installed", return_value=(OLD, OLD)), \
                patch.object(update, "fetch", side_effect=lambda url, path, *_: path.write_bytes(b"bad")), \
                patch.object(update, "apply") as apply, self.assertRaisesRegex(ValueError, "checksum"):
            update.install(self.data)
        apply.assert_not_called()

    def test_reboot_and_fallback(self):
        (self.folder / "os").mkdir()
        real_run = update.run

        def fetch(url, path, *_):
            path.write_bytes((self.folder / path.name).read_bytes())

        with patch.object(update, "installed", return_value=(OLD, OLD)), \
                patch.object(update, "fetch", side_effect=fetch), patch.object(update, "preserve_access"), \
                patch.object(update, "apply") as apply, patch.object(update, "activate") as activate, \
                patch.object(update, "run") as run:
            run.side_effect = lambda *args: None if args[0] == "systemctl" else real_run(*args)
            update.install(self.data)
            apply.assert_called_once_with(FULL, "stage")
            run.assert_called_with("systemctl", "reboot", "--no-block")
            self.assertEqual(update.PENDING.read_bytes(), self.data)
            with self.assertRaisesRegex(RuntimeError, "rolled back"):
                update.resume()
            activate.assert_not_called()
        with patch.object(update, "installed", return_value=(OLD, FULL)), \
                patch.object(Path, "exists", return_value=True), patch.object(update, "apply") as apply, \
                patch.object(update, "activate") as activate:
            update.resume()
            apply.assert_called_once_with(FULL, "booted")
            activate.assert_called_once_with(self.latest)

    def test_check_never_installs(self):
        updater = update.Updater()
        self.assertEqual(updater.request("install"), "idle")
        with patch.object(update, "fetch", side_effect=lambda url, path, *_: path.write_bytes(self.data)), \
                patch.object(update, "installed", return_value=(FULL, FULL)), patch.object(update, "install") as install:
            updater.work("check")
            self.assertEqual(updater.state, "available")
            install.assert_not_called()
            updater.state = "installing"
            self.assertEqual(updater.request("check"), "installing")
            self.assertEqual(updater.request("install"), "installing")
            install.assert_not_called()
