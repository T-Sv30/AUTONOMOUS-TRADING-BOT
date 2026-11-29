"""Generate an RSA-3072 key pair for the credential vault.

Run from backend/: python -m scripts.generate_credential_keys

Prints two env lines. Give CREDENTIALS_PUBLIC_KEY_B64 to the API process.
Give the CREDENTIALS_PRIVATE_KEY_B64 line to the worker ONLY; never to the API.
"""

import base64

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa


def generate() -> tuple[str, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    private_pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    public_pem = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    return base64.b64encode(public_pem).decode("ascii"), base64.b64encode(private_pem).decode("ascii")


def main() -> None:
    public_b64, private_b64 = generate()
    print(f"CREDENTIALS_PUBLIC_KEY_B64={public_b64}")
    print(f"CREDENTIALS_PRIVATE_KEY_B64={private_b64}")


if __name__ == "__main__":
    main()
