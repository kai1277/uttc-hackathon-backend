"""app.integrations.firebase の検証（Firebase・Google には接続しない）。

実際の Firebase Admin SDK の検証処理（署名・有効期限・aud・iss）を通すため、テスト用の RSA 鍵で
ID トークンを作り、公開鍵の取得（CertificateFetchRequest）と ADC（google.auth.default）だけを
フェイクに差し替える。
"""

import json
import logging
import threading
import time
from datetime import UTC, datetime, timedelta

import firebase_admin
import google.auth
import google.auth.credentials
import google.auth.exceptions
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from firebase_admin import _token_gen
from firebase_admin import auth as fb_auth
from google.auth import crypt
from google.auth import jwt as google_jwt

from app.integrations import firebase

PROJECT = "test-project"
KID = "test-kid"
UID = "uid-alice"


def _key_and_cert() -> tuple[bytes, bytes]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    return key_pem, cert.public_bytes(serialization.Encoding.PEM)


SIGNING_KEY, SIGNING_CERT = _key_and_cert()
OTHER_KEY, _ = _key_and_cert()


def make_token(
    *,
    key: bytes = SIGNING_KEY,
    project: str = PROJECT,
    exp_offset: int = 3600,
    sub: str = UID,
) -> str:
    now = int(time.time())
    payload = {
        "iss": f"https://securetoken.google.com/{project}",
        "aud": project,
        "sub": sub,
        "iat": now - 60,
        "auth_time": now - 60,
        "exp": now + exp_offset,
    }
    signer = crypt.RSASigner.from_string(key, key_id=KID)
    return google_jwt.encode(signer, payload).decode()


class _CertResponse:
    status = 200
    headers: dict = {}
    data = json.dumps({KID: SIGNING_CERT.decode()}).encode()


class FakeCertRequest:
    """Google の公開鍵の取得の代わりに、テスト用の証明書を返す。"""

    fail = False
    calls = 0

    def __init__(self, timeout_seconds=None) -> None:
        pass

    def __call__(self, url, method="GET", body=None, headers=None, timeout=None, **kwargs):
        FakeCertRequest.calls += 1
        if FakeCertRequest.fail:
            raise google.auth.exceptions.TransportError("SYNTH-UPSTREAM-DETAIL")
        return _CertResponse()


@pytest.fixture
def sdk(monkeypatch):
    """実 SDK + 公開鍵・ADC のフェイク。Emulator の環境変数は消しておく。"""
    monkeypatch.delenv(firebase.EMULATOR_HOST_ENV, raising=False)
    monkeypatch.setenv("FIREBASE_PROJECT_ID", PROJECT)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "some-other-gcp-project")
    monkeypatch.chdir("/")  # backend/.env を読まない
    FakeCertRequest.fail = False
    FakeCertRequest.calls = 0
    monkeypatch.setattr(_token_gen, "CertificateFetchRequest", FakeCertRequest)
    monkeypatch.setattr(
        google.auth,
        "default",
        lambda scopes=None, **_: (google.auth.credentials.AnonymousCredentials(), None),
    )
    return FakeCertRequest


def test_valid_token_returns_uid(sdk):
    assert firebase.verify_id_token(make_token()) == UID


def test_project_id_is_fixed_from_settings(sdk):
    firebase.verify_id_token(make_token())
    # GOOGLE_CLOUD_PROJECT（別の値）ではなく FIREBASE_PROJECT_ID で初期化される
    assert firebase._app.project_id == PROJECT


def test_google_cloud_project_is_used_when_firebase_project_id_is_unset(sdk, monkeypatch):
    monkeypatch.delenv("FIREBASE_PROJECT_ID")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", PROJECT)
    assert firebase.verify_id_token(make_token()) == UID


@pytest.mark.parametrize(
    ("token_kwargs", "category"),
    [
        ({"exp_offset": -60}, "expired"),
        ({"project": "another-project"}, "invalid"),  # aud / iss が別プロジェクト
        ({"key": OTHER_KEY}, "invalid"),  # 署名不正
    ],
)
def test_rejected_tokens(sdk, token_kwargs, category):
    with pytest.raises(firebase.InvalidTokenError) as info:
        firebase.verify_id_token(make_token(**token_kwargs))
    assert info.value.category == category


@pytest.mark.parametrize("token", ["not-a-jwt", "a.b.c", "x" * 100])
def test_malformed_tokens_are_invalid(sdk, token):
    with pytest.raises(firebase.InvalidTokenError) as info:
        firebase.verify_id_token(token)
    assert info.value.category == "invalid"


def test_check_revoked_is_false(sdk, monkeypatch):
    seen = {}

    def spy(token, app=None, check_revoked=None, **kwargs):
        seen["check_revoked"] = check_revoked
        seen["app"] = app
        return {"uid": UID}

    monkeypatch.setattr(fb_auth, "verify_id_token", spy)
    assert firebase.verify_id_token("t") == UID
    assert seen["check_revoked"] is False
    assert seen["app"] is firebase._app


@pytest.mark.parametrize(
    "exc",
    [
        fb_auth.RevokedIdTokenError("revoked"),
        fb_auth.UserDisabledError("disabled"),
    ],
)
def test_revoked_and_disabled_are_401(sdk, monkeypatch, exc):
    def raise_(*args, **kwargs):
        raise exc

    monkeypatch.setattr(fb_auth, "verify_id_token", raise_)
    with pytest.raises(firebase.InvalidTokenError) as info:
        firebase.verify_id_token("t")
    assert info.value.category == "revoked"


def test_certificate_fetch_failure_is_unavailable(sdk, caplog):
    sdk.fail = True
    token = make_token()
    with caplog.at_level(logging.INFO, logger="uvicorn.error"):
        with pytest.raises(firebase.AuthUnavailableError) as info:
            firebase.verify_id_token(token)
    assert info.value.code == "auth_unavailable"
    assert info.value.status_code == 503
    assert "certificate_fetch_failed" in caplog.text
    assert "SYNTH-UPSTREAM-DETAIL" not in caplog.text
    assert token not in caplog.text


def test_adc_failure_is_unavailable(sdk, monkeypatch, caplog):
    def no_adc(scopes=None, **_):
        raise google.auth.exceptions.DefaultCredentialsError("SYNTH-ADC-DETAIL")

    monkeypatch.setattr(google.auth, "default", no_adc)
    with caplog.at_level(logging.INFO, logger="uvicorn.error"):
        with pytest.raises(firebase.AuthUnavailableError):
            firebase.verify_id_token(make_token())
    assert "SYNTH-ADC-DETAIL" not in caplog.text


def test_missing_project_id_is_unavailable(sdk, monkeypatch):
    monkeypatch.delenv("FIREBASE_PROJECT_ID")
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT")
    with pytest.raises(firebase.AuthUnavailableError):
        firebase.verify_id_token(make_token())
    assert firebase._app is None


def test_emulator_env_rejects_without_verifying(sdk, monkeypatch, caplog):
    host = "127.0.0.1:9099"
    monkeypatch.setenv(firebase.EMULATOR_HOST_ENV, host)
    called = []
    monkeypatch.setattr(fb_auth, "verify_id_token", lambda *a, **k: called.append(1))
    with caplog.at_level(logging.INFO, logger="uvicorn.error"):
        with pytest.raises(firebase.AuthUnavailableError):
            firebase.verify_id_token(make_token())
    assert called == []
    assert firebase._app is None
    assert "emulator_env_detected" in caplog.text
    assert host not in caplog.text


def test_concurrent_first_use_initializes_once(sdk, monkeypatch):
    real_initialize = firebase_admin.initialize_app
    calls = []

    def slow_initialize(*args, **kwargs):
        calls.append(1)
        time.sleep(0.05)  # 他のスレッドが初期化に入り込む余地を作る
        return real_initialize(*args, **kwargs)

    monkeypatch.setattr(firebase_admin, "initialize_app", slow_initialize)
    workers = 8
    barrier = threading.Barrier(workers)
    results, errors = [], []

    def worker():
        barrier.wait()
        try:
            results.append(firebase._get_app(PROJECT))
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert len(calls) == 1
    assert len({id(app) for app in results}) == 1


def test_reset_app_allows_reinitialization(sdk):
    firebase.verify_id_token(make_token())
    firebase.reset_app()
    assert firebase._app is None
    assert firebase.verify_id_token(make_token()) == UID
