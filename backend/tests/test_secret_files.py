"""Follow-up to M2: secrets may come from mounted files through NAME_FILE."""

import pytest

from services.settings_v2 import load_secret_files


def test_file_value_is_loaded_and_stripped(tmp_path):
    secret = tmp_path / "jwt"
    secret.write_text("x" * 40 + "\n")
    environ = {"JWT_SECRET_FILE": str(secret)}
    assert load_secret_files(environ) == ["JWT_SECRET"]
    assert environ["JWT_SECRET"] == "x" * 40


def test_loading_twice_is_harmless(tmp_path):
    secret = tmp_path / "mongo"
    secret.write_text("mongodb://user:pass@db:27017")
    environ = {"MONGO_URL_FILE": str(secret)}
    load_secret_files(environ)
    load_secret_files(environ)
    assert environ["MONGO_URL"] == "mongodb://user:pass@db:27017"


def test_conflicting_value_and_file_is_an_error_without_the_contents(tmp_path):
    secret = tmp_path / "jwt"
    secret.write_text("file-secret-value-that-must-not-leak")
    environ = {"JWT_SECRET_FILE": str(secret), "JWT_SECRET": "env-secret-value"}
    with pytest.raises(ValueError) as excinfo:
        load_secret_files(environ)
    assert "not both" in str(excinfo.value)
    assert "file-secret-value" not in str(excinfo.value) and "env-secret-value" not in str(excinfo.value)


def test_missing_or_empty_file_is_an_error(tmp_path):
    with pytest.raises(ValueError, match="CREDENTIALS_PRIVATE_KEY_B64_FILE"):
        load_secret_files({"CREDENTIALS_PRIVATE_KEY_B64_FILE": str(tmp_path / "absent")})
    empty = tmp_path / "empty"
    empty.write_text("\n")
    with pytest.raises(ValueError, match="empty"):
        load_secret_files({"LIVE_APPROVAL_TOKEN_FILE": str(empty)})


def test_names_without_a_file_are_left_alone():
    environ = {"JWT_SECRET": "from-env"}
    assert load_secret_files(environ) == []
    assert environ == {"JWT_SECRET": "from-env"}
