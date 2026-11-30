"""Envelope encryption for the secrets that the owner types, such as a site password.

Each secret gets its own random data key. The data key encrypts the secret, and the master
key encrypts the data key, both with AES-256-GCM. Only the environment holds the master
key, so the database alone does not give a secret. The sealed value names its master key
(kid). TODO: Add a key ring to rotate the master key: seal the data keys again with the new
key. The secrets stay as they are.

The context (the session, with its creation time) is authenticated data in both layers:
a sealed value that is copied to another session does not open.
"""

from __future__ import annotations

import base64
import json
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

KEY_BYTES = 32
NONCE_BYTES = 12


class SecretError(Exception):
    """A sealed value that does not open: another key, another context, or damaged."""


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class SecretBox:
    def __init__(self, master_key: bytes, key_id: str = "1") -> None:
        if len(master_key) != KEY_BYTES:
            raise ValueError(f"The master key must be {KEY_BYTES} bytes")
        self._master = AESGCM(master_key)
        self._key_id = key_id

    def __repr__(self) -> str:
        return f"SecretBox(kid={self._key_id!r})"

    def seal(self, secret: str, context: str) -> str:
        aad = context.encode()
        data_key = AESGCM.generate_key(bit_length=KEY_BYTES * 8)
        n1, n2 = os.urandom(NONCE_BYTES), os.urandom(NONCE_BYTES)
        envelope = {
            "v": 1,
            "kid": self._key_id,
            "dk": _b64(n1 + self._master.encrypt(n1, data_key, aad)),
            "ct": _b64(n2 + AESGCM(data_key).encrypt(n2, secret.encode(), aad)),
        }
        return _b64(json.dumps(envelope, separators=(",", ":")).encode())

    def open(self, sealed: str, context: str) -> str:
        aad = context.encode()
        try:
            envelope = json.loads(_unb64(sealed))
            if envelope.get("v") != 1 or envelope.get("kid") != self._key_id:
                raise SecretError("The sealed value has another version or master key")
            dk, ct = _unb64(envelope["dk"]), _unb64(envelope["ct"])
            data_key = self._master.decrypt(dk[:NONCE_BYTES], dk[NONCE_BYTES:], aad)
            return AESGCM(data_key).decrypt(ct[:NONCE_BYTES], ct[NONCE_BYTES:], aad).decode()
        except SecretError:
            raise
        except (InvalidTag, ValueError, KeyError, TypeError, AttributeError) as e:
            raise SecretError("The sealed value does not open") from e
