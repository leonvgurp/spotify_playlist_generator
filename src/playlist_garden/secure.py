"""Encryption at rest, the light way: Fernet (AES-128-CBC + HMAC) from the `cryptography` package.

The key lives in PLAYLIST_KEY_FILE, outside the repository and data/. The file is created (mode
0600, directory 0700) only if it does not exist; an existing file is used as is and is never
overwritten, regenerated, printed, logged or copied. If encrypted data exists but the key file is
missing, we stop with a clear message: nothing is silently re-keyed (Spotify-derived data is
disposable: reconnect Spotify).

What is encrypted: the stored Spotify token record, Spotify-derived registry values and export
records, and review files. Values carry a version prefix so the format can change.
Out of scope: key rotation, an OS keychain.
"""

import os
import stat
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

PREFIX = "enc1:"
REPO = Path(__file__).resolve().parents[2]


class KeyMissing(RuntimeError):
    """Encrypted data exists but its key file is gone."""


class Tampered(RuntimeError):
    """Encrypted data did not verify (wrong key or modified)."""


class KeyLocation(RuntimeError):
    """The key file would sit somewhere it must not."""


def inside(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


class Vault:
    def __init__(self, key_file):
        self.path = Path(key_file).expanduser()
        if inside(self.path, REPO):
            raise KeyLocation("The key file must be outside the repository and its data/ folder.")
        self._fernet = None

    def _create(self):
        """First use only: make the key file. O_EXCL means an existing file is never touched."""
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(Fernet.generate_key())

    def _load(self, creating):
        if self._fernet:
            return self._fernet
        if not self.path.exists():
            if not creating:
                raise KeyMissing(
                    "Encrypted data exists but the key file is missing. Reconnect Spotify: "
                    "Spotify-derived data is disposable and is not re-keyed silently."
                )
            self._create()
        self._fernet = Fernet(self.path.read_bytes().strip())  # read only for the cipher
        return self._fernet

    def encrypt(self, text: str) -> str:
        return PREFIX + self._load(creating=True).encrypt(text.encode()).decode()

    def decrypt(self, value: str) -> str:
        if not value.startswith(PREFIX):
            raise ValueError("not an encrypted value")
        try:
            return self._load(creating=False).decrypt(value[len(PREFIX) :].encode()).decode()
        except InvalidToken:
            raise Tampered("An encrypted value did not verify (wrong key, or it was changed).") from None  # fmt: skip

    @staticmethod
    def is_encrypted(value) -> bool:
        return isinstance(value, str) and value.startswith(PREFIX)

    def mode_ok(self) -> bool:
        """Key file is 0600 (checked from metadata, never by reading it)."""
        return self.path.exists() and stat.S_IMODE(self.path.stat().st_mode) == 0o600

    @classmethod
    def default(cls):
        from .config import default_key_file

        return cls(default_key_file())
