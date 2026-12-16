"""Encrypted storage for a single account, using a key supplied by the service manager."""

import base64
import json
import os
from pathlib import Path
import tempfile

from cryptography.fernet import Fernet, InvalidToken


class PasswordStore:
    def __init__(self, path, key):
        self.path = Path(path)
        self.cipher = Fernet(base64.urlsafe_b64encode(key))

    def get(self, account):
        try:
            record = json.loads(self.cipher.decrypt(self.path.read_bytes()))
        except (FileNotFoundError, InvalidToken):
            return None
        if record["account"] == account.strip().lower():
            return record["password"]
        return None

    def save(self, account, password):
        record = {"account": account.strip().lower(), "password": password}
        encrypted = self.cipher.encrypt(json.dumps(record).encode("utf-8"))
        fd, temporary = tempfile.mkstemp(dir=self.path.parent, prefix=".icloud-password-")
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(encrypted)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, self.path)
            self._sync_directory()
        finally:
            Path(temporary).unlink(missing_ok=True)

    def clear(self):
        try:
            self.path.unlink()
        except FileNotFoundError:
            return
        self._sync_directory()

    def _sync_directory(self):
        directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
