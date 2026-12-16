import os
from pathlib import Path
import stat
import unittest
from unittest.mock import patch

from helpers import TempDirTestCase

try:
    from photoframe.password_store import PasswordStore
except ModuleNotFoundError as error:
    if error.name != "cryptography":
        raise
    PasswordStore = None


@unittest.skipIf(PasswordStore is None, "Requires the iCloud dependencies")
class PasswordStoreTests(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.path = Path(self.tmp) / "icloud-password.enc"
        self.key = os.urandom(32)
        self.store = PasswordStore(self.path, self.key)
        self.account = "owner@example.invalid"
        self.password = "synthetic test password"

    def test_restart_and_disconnect(self):
        self.assertIsNone(self.store.get(self.account))
        self.store.save(self.account.upper(), self.password)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        encoded = self.path.read_bytes()
        self.assertNotIn(self.account.encode(), encoded)
        self.assertNotIn(self.password.encode(), encoded)
        reopened = PasswordStore(self.path, self.key)
        self.assertEqual(reopened.get(self.account), self.password)
        self.assertIsNone(reopened.get("other@example.invalid"))
        reopened.clear()
        reopened.clear()
        self.assertFalse(self.path.exists())

    def test_wrong_key_and_tampering(self):
        self.store.save(self.account, self.password)
        self.assertIsNone(PasswordStore(self.path, os.urandom(32)).get(self.account))
        self.path.write_bytes(b"invalid ciphertext")
        self.assertIsNone(self.store.get(self.account))

    def test_failed_replacement_preserves_previous_record(self):
        self.store.save(self.account, self.password)
        with patch("photoframe.password_store.os.replace", side_effect=OSError):
            with self.assertRaises(OSError):
                self.store.save(self.account, "replacement")
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        self.assertEqual(self.store.get(self.account), self.password)

    def test_service_manager_credential_enables_storage(self):
        from server import make_icloud_provider

        directory = Path(self.tmp) / "credentials"
        directory.mkdir()
        key_path = directory / "icloud-password-key"
        with patch.dict(os.environ, {"CREDENTIALS_DIRECTORY": str(directory)}), \
                patch("photoframe.icloud.ICloudProvider") as provider:
            for invalid in (None, self.key[:-1], self.key + b"x"):
                if invalid is not None:
                    key_path.write_bytes(invalid)
                make_icloud_provider(self.tmp)
                self.assertIsNone(provider.call_args.kwargs["password_store"])
            key_path.write_bytes(self.key)
            make_icloud_provider(self.tmp)
            service_store = provider.call_args.kwargs["password_store"]
            service_store.save(self.account, self.password)
            self.assertEqual(self.store.get(self.account), self.password)
