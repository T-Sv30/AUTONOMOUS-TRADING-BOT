"""M2 task 4: envelope-encrypted credential vault."""

import base64
import json
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import ValidationError

from scripts.generate_credential_keys import generate
from services.credential_vault_v2 import (
    CredentialOpener,
    CredentialSealer,
    CredentialVaultError,
    opener_from_settings,
    sealer_from_settings,
)
from services.settings_v2 import SettingsV2

API_KEY = "api-key-ABCD1234-visible"
API_SECRET = "super-secret-value-XYZ987"
SECRET = {"api_key": API_KEY, "api_secret": API_SECRET}


@pytest.fixture(scope="module")
def keypair():
    pub, priv = generate()
    return base64.b64decode(pub), base64.b64decode(priv), pub, priv


def test_seal_then_open_round_trips(keypair):
    pub, priv, _, _ = keypair
    sealed = CredentialSealer(pub).seal(SECRET)
    assert sealed["v"] == 1 and len(sealed["key_id"]) == 16
    assert CredentialOpener(priv).open(sealed) == SECRET
    assert sealed["key_id"] == CredentialOpener(priv).key_id


def test_sealed_record_contains_no_plaintext(keypair):
    blob = json.dumps(CredentialSealer(keypair[0]).seal(SECRET))
    assert API_KEY not in blob and API_SECRET not in blob


def test_two_seals_of_the_same_secret_differ(keypair):
    sealer = CredentialSealer(keypair[0])
    a, b = sealer.seal(SECRET), sealer.seal(SECRET)
    assert a["token"] != b["token"] and a["wrapped_key"] != b["wrapped_key"]


def test_opener_rejects_other_key_pair(keypair):
    sealed = CredentialSealer(keypair[0]).seal(SECRET)
    other_priv = base64.b64decode(generate()[1])
    with pytest.raises(CredentialVaultError):
        CredentialOpener(other_priv).open(sealed)


def test_opener_rejects_bad_records(keypair):
    pub, priv, _, _ = keypair
    opener = CredentialOpener(priv)
    sealed = CredentialSealer(pub).seal(SECRET)
    other = CredentialSealer(pub).seal(SECRET)
    for bad in (
        {**sealed, "v": 2},
        {**sealed, "token": other["token"]},
        {**sealed, "token": "not-a-token"},
        {**sealed, "wrapped_key": "!!!"},
        {**sealed, "wrapped_key": base64.b64encode(b"x" * 384).decode()},
        {k: v for k, v in sealed.items() if k != "token"},
    ):
        with pytest.raises(CredentialVaultError) as exc:
            opener.open(bad)
        assert API_SECRET not in str(exc.value)


def test_non_json_plaintext_is_not_kept_as_the_error_cause(keypair):
    from cryptography.fernet import Fernet

    from services.credential_vault_v2 import _oaep

    pub, priv, _, _ = keypair
    data_key = Fernet.generate_key()
    sealed = {
        **CredentialSealer(pub).seal(SECRET),
        "wrapped_key": base64.b64encode(serialization.load_pem_public_key(pub).encrypt(data_key, _oaep())).decode(),
        "token": Fernet(data_key).encrypt(f"not json {API_SECRET}".encode()).decode(),
    }
    with pytest.raises(CredentialVaultError) as exc:
        CredentialOpener(priv).open(sealed)
    # A JSONDecodeError cause would carry the decrypted text in .doc.
    assert exc.value.__cause__ is None
    assert exc.value.__suppress_context__ is True


def test_rejects_small_and_non_rsa_public_keys():
    small = rsa.generate_private_key(public_exponent=65537, key_size=2048).public_key()
    pem = small.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    with pytest.raises(CredentialVaultError):
        CredentialSealer(pem)
    from cryptography.hazmat.primitives.asymmetric import ec

    ec_pem = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    with pytest.raises(CredentialVaultError):
        CredentialSealer(ec_pem)
    with pytest.raises(CredentialVaultError):
        CredentialSealer(b"garbage")


def test_from_settings(keypair):
    _, _, pub_b64, priv_b64 = keypair
    empty = SettingsV2(debug=True, jwt_secret="debug")
    assert sealer_from_settings(empty) is None and opener_from_settings(empty) is None
    both = SettingsV2(debug=True, jwt_secret="debug", credentials_public_key_b64=pub_b64, credentials_private_key_b64=priv_b64)
    assert opener_from_settings(both).open(sealer_from_settings(both).seal(SECRET)) == SECRET
    bad = SettingsV2(debug=True, jwt_secret="debug", credentials_public_key_b64="***")
    with pytest.raises(CredentialVaultError):
        sealer_from_settings(bad)


@pytest.mark.parametrize("role", ["api", "indexes"])
def test_non_worker_role_with_private_key_fails_settings(role):
    with pytest.raises(ValidationError) as exc:
        SettingsV2(debug=False, runtime_role=role, jwt_secret="x" * 40, credentials_private_key_b64="abc")
    assert "CREDENTIALS_PRIVATE_KEY_B64" in str(exc.value)


def test_debug_api_may_hold_private_key():
    s = SettingsV2(debug=True, runtime_role="api", jwt_secret="debug", credentials_private_key_b64="abc")
    assert s.credentials_private_key_b64 == "abc"


@pytest.mark.parametrize("role", ["worker", "all"])
def test_worker_and_all_may_hold_private_key(role):
    s = SettingsV2(debug=False, runtime_role=role, jwt_secret="x" * 40, credentials_private_key_b64="abc")
    assert s.credentials_private_key_b64 == "abc"


def test_generator_runs_as_module_and_prints_two_lines():
    backend = Path(__file__).resolve().parent.parent
    out = subprocess.run([sys.executable, "-m", "scripts.generate_credential_keys"], cwd=backend, capture_output=True, text=True, check=True)
    lines = out.stdout.strip().splitlines()
    assert [ln.split("=", 1)[0] for ln in lines] == ["CREDENTIALS_PUBLIC_KEY_B64", "CREDENTIALS_PRIVATE_KEY_B64"]
