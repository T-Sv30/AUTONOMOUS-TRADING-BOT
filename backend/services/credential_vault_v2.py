"""Envelope-encrypted credential vault.

The API process may only SEAL a secret (it holds the RSA public key). Only the worker
holds the private key and can OPEN a sealed record. Each seal uses a fresh Fernet key,
which is wrapped with RSA-OAEP (MGF1-SHA256, SHA-256).
"""

import base64
import binascii
import hashlib
import json
from typing import Any

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

SEALED_VERSION = 1
MIN_RSA_BITS = 3072


class CredentialVaultError(Exception):
    """Raised for any vault failure. Messages never include secret material."""


def _oaep() -> padding.OAEP:
    return padding.OAEP(mgf=padding.MGF1(algorithm=hashes.SHA256()), algorithm=hashes.SHA256(), label=None)


def _check_size(key: Any) -> None:
    if not isinstance(key, (rsa.RSAPublicKey, rsa.RSAPrivateKey)):
        raise CredentialVaultError("Credential key must be an RSA key")
    if key.key_size < MIN_RSA_BITS:
        raise CredentialVaultError(f"Credential key must be at least {MIN_RSA_BITS} bits")


def key_id_for(public_key: rsa.RSAPublicKey) -> str:
    der = public_key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return hashlib.sha256(der).hexdigest()[:16]


class CredentialSealer:
    def __init__(self, public_key_pem: bytes):
        try:
            key = serialization.load_pem_public_key(public_key_pem)
        except (ValueError, TypeError, UnsupportedAlgorithm) as exc:
            raise CredentialVaultError("Credential public key is not valid PEM") from exc
        _check_size(key)
        self._public_key = key
        self.key_id = key_id_for(key)

    def seal(self, secret: dict[str, str]) -> dict[str, Any]:
        data_key = Fernet.generate_key()
        payload = json.dumps(secret, separators=(",", ":"), sort_keys=True).encode("utf-8")
        token = Fernet(data_key).encrypt(payload)
        wrapped = self._public_key.encrypt(data_key, _oaep())
        return {
            "v": SEALED_VERSION,
            "key_id": self.key_id,
            "wrapped_key": base64.b64encode(wrapped).decode("ascii"),
            "token": token.decode("ascii"),
        }


class CredentialOpener:
    def __init__(self, private_key_pem: bytes):
        try:
            key = serialization.load_pem_private_key(private_key_pem, password=None)
        except (ValueError, TypeError, UnsupportedAlgorithm) as exc:
            raise CredentialVaultError("Credential private key is not valid PEM") from exc
        _check_size(key)
        self._private_key = key
        self.key_id = key_id_for(key.public_key())

    def open(self, sealed: dict[str, Any]) -> dict[str, str]:
        if not isinstance(sealed, dict) or sealed.get("v") != SEALED_VERSION:
            raise CredentialVaultError("Unsupported sealed credential version")
        if sealed.get("key_id") != self.key_id:
            raise CredentialVaultError("Sealed credential was made for a different key")
        try:
            wrapped = base64.b64decode(sealed["wrapped_key"], validate=True)
            data_key = self._private_key.decrypt(wrapped, _oaep())
        except (KeyError, TypeError, ValueError, binascii.Error):
            raise CredentialVaultError("Could not unwrap credential key") from None
        try:
            plaintext = Fernet(data_key).decrypt(sealed["token"])
            secret = json.loads(plaintext)
        except (KeyError, TypeError, ValueError, InvalidToken):
            # from None: a JSONDecodeError keeps the decrypted plaintext in .doc, so it must not ride along as __cause__.
            raise CredentialVaultError("Could not decrypt credential") from None
        if not isinstance(secret, dict):
            raise CredentialVaultError("Could not decrypt credential")
        return secret


def _pem_from_b64(value: str) -> bytes:
    try:
        return base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise CredentialVaultError("Credential key is not valid base64") from exc


def sealer_from_settings(settings: Any) -> CredentialSealer | None:
    value = (settings.credentials_public_key_b64 or "").strip()
    return CredentialSealer(_pem_from_b64(value)) if value else None


def opener_from_settings(settings: Any) -> CredentialOpener | None:
    value = (settings.credentials_private_key_b64 or "").strip()
    return CredentialOpener(_pem_from_b64(value)) if value else None
