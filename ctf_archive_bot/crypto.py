"""Flag material at rest: SHA-256 always, AES-GCM when a key is available."""

import hashlib
import os
import secrets
from pathlib import Path


def digest(flag):
    return hashlib.sha256(flag.encode("utf-8")).hexdigest()


class Vault:
    """One 32-byte key, from the systemd credential, the environment or a 0600 file."""

    def __init__(self, path):
        self.path = Path(path)
        self._key = None
        self._loaded = False

    def _environment_key(self):
        raw = os.environ.get("CTF_ARCHIVE_BOT_FLAG_KEY", "").strip()
        if not raw:
            return None
        try:
            key = bytes.fromhex(raw)
        except ValueError:
            raise ValueError("CTF_ARCHIVE_BOT_FLAG_KEY must be 64 hex characters") from None
        if len(key) != 32:
            raise ValueError("CTF_ARCHIVE_BOT_FLAG_KEY must be 32 bytes (64 hex characters)")
        return key

    def key(self):
        if not self._loaded:
            self._loaded = True
            self._key = self._environment_key() or self._read_or_create()
        return self._key

    def _read_or_create(self):
        try:
            import cryptography  # noqa: F401  # Confirm the optional encryption backend can be imported.
        except ImportError:
            return None
        if self.path.exists():
            key = self.path.read_bytes()
            if len(key) != 32:
                raise ValueError(f"{self.path} must hold exactly 32 bytes")
            return key
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        key = secrets.token_bytes(32)
        descriptor = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(key)
        return key

    def seal(self, flag):
        key = self.key()
        if key is None:
            return None, None
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        nonce = secrets.token_bytes(12)
        return AESGCM(key).encrypt(nonce, flag.encode("utf-8"), b"ctf-archive-flag"), nonce

    def open(self, cipher, nonce):
        key = self.key()
        if key is None or cipher is None or nonce is None:
            return None
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        return AESGCM(key).decrypt(nonce, cipher, b"ctf-archive-flag").decode("utf-8")
