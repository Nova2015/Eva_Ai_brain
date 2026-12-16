"""Regression tests for the shared JWT authentication dependency."""

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from jose import jwt

from src.auth_dependency import get_user_id


def _credentials(payload, secret="test-secret"):
    token = jwt.encode(payload, secret, algorithm="HS256")
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


def test_get_user_id_accepts_legacy_evaguard_user_id_claim(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "test-secret")
    monkeypatch.delenv("EVA_ENV", raising=False)
    monkeypatch.delenv("EVA_ALLOW_DEMO_AUTH", raising=False)

    assert get_user_id(_credentials({"user_id": "eva-owner"})) == "eva-owner"


def test_get_user_id_accepts_standard_subject_claim(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "test-secret")
    monkeypatch.delenv("EVA_ENV", raising=False)
    monkeypatch.delenv("EVA_ALLOW_DEMO_AUTH", raising=False)

    assert get_user_id(_credentials({"sub": "jwt-owner"})) == "jwt-owner"


def test_get_user_id_prefers_user_id_when_both_claims_exist(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "test-secret")

    credentials = _credentials({"user_id": "eva-owner", "sub": "other-owner"})
    assert get_user_id(credentials) == "eva-owner"


def test_get_user_id_rejects_token_without_identity_claim(monkeypatch):
    monkeypatch.setenv("SECRET_KEY", "test-secret")

    try:
        get_user_id(_credentials({"role": "user"}))
    except HTTPException as exc:
        assert exc.status_code == 401
    else:
        raise AssertionError("Token without an identity claim must be rejected")
