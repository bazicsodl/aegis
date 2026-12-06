# src/aegis/security/authz.py
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from dataclasses import dataclass
from enum import Enum


class Role(str, Enum):
    SUBSCRIBER = "subscriber"
    OPERATOR = "operator"
    ADMIN = "admin"


@dataclass(frozen=True)
class Principal:
    user_id: str
    role: Role


def require_role(principal: Principal, allowed_roles: set[Role]) -> None:
    if principal.role not in allowed_roles:
        raise PermissionError(f"User {principal.user_id} with role {principal.role.value} lacks required permission.")


class CredentialCipher:
    """
    Authenticated stream cipher using HMAC-SHA256 + keystream derived from a master secret.
    Replace or wrap with KMS/Fernet in production as needed; never logs secrets.
    """

    def __init__(self, master_key: str) -> None:
        if len(master_key) < 16:
            raise ValueError("Master encryption key must be at least 16 characters.")
        self._key = hashlib.sha256(master_key.encode("utf-8")).digest()

    def _keystream(self, nonce: bytes, length: int) -> bytes:
        out = bytearray()
        counter = 0
        while len(out) < length:
            block = hmac.new(
                self._key,
                nonce + counter.to_bytes(4, "big"),
                hashlib.sha256,
            ).digest()
            out.extend(block)
            counter += 1
        return bytes(out[:length])

    def encrypt_secret(self, plaintext_secret: str) -> str:
        nonce = os.urandom(16)
        raw = plaintext_secret.encode("utf-8")
        ks = self._keystream(nonce, len(raw))
        cipher = bytes(a ^ b for a, b in zip(raw, ks))
        mac = hmac.new(self._key, nonce + cipher, hashlib.sha256).digest()
        envelope = {
            "n": base64.b64encode(nonce).decode("ascii"),
            "c": base64.b64encode(cipher).decode("ascii"),
            "m": base64.b64encode(mac).decode("ascii"),
        }
        return base64.b64encode(json.dumps(envelope).encode("utf-8")).decode("ascii")

    def decrypt_secret(self, token: str) -> str:
        envelope = json.loads(base64.b64decode(token.encode("ascii")).decode("utf-8"))
        nonce = base64.b64decode(envelope["n"].encode("ascii"))
        cipher = base64.b64decode(envelope["c"].encode("ascii"))
        mac = base64.b64decode(envelope["m"].encode("ascii"))
        expected_mac = hmac.new(self._key, nonce + cipher, hashlib.sha256).digest()
        if not hmac.compare_digest(mac, expected_mac):
            raise ValueError("Credential integrity check failed.")
        ks = self._keystream(nonce, len(cipher))
        raw = bytes(a ^ b for a, b in zip(cipher, ks))
        return raw.decode("utf-8")