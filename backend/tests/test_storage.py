"""GCS 連携（app/integrations/storage.py）の検証。GCS・IAM には接続せず、モックで再現する。

infra/INFRA-01-auth-storage.md §9.4 の IAM 異常系（403・トークン更新・時間の上限・ログ）を含む。
"""

import logging
import threading
import time
from datetime import timedelta
from unittest import mock

import pytest

from app.config import Settings
from app.integrations import storage as storage_module
from app.integrations.storage import GcsImageStorage, StorageUnavailableError

SECRET_TOKEN = "SYNTH-ACCESS-TOKEN-0001"
SECRET_BODY = "SYNTH-UPSTREAM-BODY-signBlob-denied"
SA_EMAIL = "signer@example.iam.gserviceaccount.com"


def _settings(**kw) -> Settings:
    values = {"gcs_bucket_name": "synthetic-bucket", "image_signed_url_ttl_seconds": 900}
    values.update(kw)
    return Settings(_env_file=None, **values)


class FakeCredentials:
    """秘密鍵を持たない認証情報（Cloud Run の Compute 認証情報相当）。"""

    def __init__(self, refresh_error: Exception | None = None) -> None:
        self.valid = False
        self.token = None
        self.service_account_email = "default"
        self.refresh_calls = 0
        self._refresh_error = refresh_error

    def refresh(self, request) -> None:
        self.refresh_calls += 1
        if self._refresh_error is not None:
            raise self._refresh_error
        self.valid = True
        self.token = SECRET_TOKEN
        self.service_account_email = SA_EMAIL


@pytest.fixture
def gcs(monkeypatch):
    """google.auth.default と storage.Client をモックにした GcsImageStorage。"""
    credentials = FakeCredentials()
    client = mock.MagicMock()
    bucket = client.bucket.return_value
    monkeypatch.setattr(
        "google.auth.default", lambda scopes=None: (credentials, "synthetic-project")
    )
    monkeypatch.setattr("google.cloud.storage.Client", lambda **kw: client)
    storage = GcsImageStorage(_settings())
    return storage, client, bucket, credentials


def test_unconfigured_storage_raises_503_only_when_used():
    storage = GcsImageStorage(_settings(gcs_bucket_name=None))
    assert storage.signed_urls([]) == {}
    for call in (
        lambda: storage.signed_url("images/a.jpg"),
        lambda: storage.upload("images/a.jpg", b"x", "image/jpeg"),
        lambda: storage.delete("images/a.jpg"),
    ):
        with pytest.raises(StorageUnavailableError) as info:
            call()
        assert info.value.code == "storage_unavailable" and info.value.status_code == 503


def test_get_image_storage_does_not_connect(monkeypatch):
    monkeypatch.setattr("google.auth.default", mock.Mock(side_effect=AssertionError("connected")))
    storage_module.clear_storage_cache()
    assert isinstance(storage_module.get_image_storage(), GcsImageStorage)
    storage_module.clear_storage_cache()


def test_uses_client_bucket_not_get_bucket(gcs):
    storage, client, bucket, _ = gcs
    bucket.blob.return_value.generate_signed_url.return_value = "https://signed.example/a"
    storage.signed_url("images/a.jpg")
    client.bucket.assert_called_once_with("synthetic-bucket")
    client.get_bucket.assert_not_called()


def test_signed_url_v4_get_with_iam_signing(gcs):
    storage, _, bucket, credentials = gcs
    blob = bucket.blob.return_value
    blob.generate_signed_url.return_value = "https://signed.example/a"
    assert storage.signed_urls(["images/a.jpg", "images/a.jpg"]) == {
        "images/a.jpg": "https://signed.example/a"
    }
    blob.generate_signed_url.assert_called_once()
    kwargs = blob.generate_signed_url.call_args.kwargs
    assert (kwargs["version"], kwargs["method"]) == ("v4", "GET")
    assert kwargs["expiration"] == timedelta(seconds=900)
    signing = kwargs["credentials"]
    from google.auth import credentials as ga_credentials

    assert isinstance(signing, ga_credentials.Signing)  # generate_signed_url が受け付ける
    assert signing.signer_email == SA_EMAIL
    assert credentials.refresh_calls == 1
    storage.signed_url("images/b.jpg")
    assert credentials.refresh_calls == 1  # 有効なトークンは再取得しない


def test_iam_signer_and_refresh_use_request_timeout(gcs, monkeypatch):
    storage, _, bucket, credentials = gcs
    captured = {}

    class FakeSigner:
        def __init__(self, request, creds, email):
            captured["timeout"] = request.keywords["timeout"]
            captured["email"] = email

        def sign(self, message):
            return b"sig"

    monkeypatch.setattr("google.auth.iam.Signer", FakeSigner)
    seen = {}
    original = credentials.refresh
    credentials.refresh = lambda request: (
        seen.update(t=request.keywords["timeout"]),
        original(request),
    )
    bucket.blob.return_value.generate_signed_url.return_value = "https://signed.example/a"
    storage.signed_url("images/a.jpg")
    signing = bucket.blob.return_value.generate_signed_url.call_args.kwargs["credentials"]
    assert signing.sign_bytes(b"m") == b"sig"
    assert captured == {"timeout": storage_module.IAM_REQUEST_TIMEOUT_SECONDS, "email": SA_EMAIL}
    assert seen["t"] == storage_module.IAM_REQUEST_TIMEOUT_SECONDS


def test_signing_service_account_setting_is_used(monkeypatch):
    credentials = FakeCredentials()
    client = mock.MagicMock()
    monkeypatch.setattr("google.auth.default", lambda scopes=None: (credentials, "p"))
    monkeypatch.setattr("google.cloud.storage.Client", lambda **kw: client)
    storage = GcsImageStorage(_settings(gcs_signing_service_account="other@example.com"))
    blob = client.bucket.return_value.blob.return_value
    blob.generate_signed_url.return_value = "https://signed.example/a"
    storage.signed_url("images/a.jpg")
    assert blob.generate_signed_url.call_args.kwargs["credentials"].signer_email == (
        "other@example.com"
    )


def test_token_lock_wait_is_bounded(gcs, monkeypatch):
    storage, _, bucket, _ = gcs
    monkeypatch.setattr(storage_module, "SIGNING_TIMEOUT_SECONDS", 0.2)
    storage._get_bucket()
    storage._token_lock.acquire()  # 別のスレッドがトークン更新中で止まっている状況
    try:
        with pytest.raises(StorageUnavailableError):
            storage.signed_url("images/a.jpg")
    finally:
        storage._token_lock.release()


def _assert_safe_logs(caplog) -> None:
    text = caplog.text
    assert SECRET_TOKEN not in text
    assert SECRET_BODY not in text
    assert "https://" not in text
    assert "Storage operation failed" in text


def test_iam_403_becomes_503_without_leaking(gcs, caplog):
    from google.auth.exceptions import TransportError

    storage, _, bucket, _ = gcs
    bucket.blob.return_value.generate_signed_url.side_effect = TransportError(
        f'Error calling the IAM signBytes API: b\'{{"error": 403, "message": "{SECRET_BODY}"}}\''
    )
    caplog.set_level(logging.INFO)
    with pytest.raises(StorageUnavailableError):
        storage.signed_url("images/a.jpg")
    _assert_safe_logs(caplog)
    assert "error_type=TransportError" in caplog.text


def test_token_refresh_failure_becomes_503(monkeypatch, caplog):
    from google.auth.exceptions import RefreshError

    credentials = FakeCredentials(refresh_error=RefreshError(SECRET_BODY))
    monkeypatch.setattr("google.auth.default", lambda scopes=None: (credentials, "p"))
    monkeypatch.setattr("google.cloud.storage.Client", lambda **kw: mock.MagicMock())
    storage = GcsImageStorage(_settings())
    with pytest.raises(StorageUnavailableError):
        storage.signed_url("images/a.jpg")
    _assert_safe_logs(caplog)


def test_unknown_signing_identity_becomes_503(monkeypatch):
    credentials = FakeCredentials()
    credentials.refresh = lambda request: setattr(credentials, "valid", True)  # email は "default"
    monkeypatch.setattr("google.auth.default", lambda scopes=None: (credentials, "p"))
    monkeypatch.setattr("google.cloud.storage.Client", lambda **kw: mock.MagicMock())
    with pytest.raises(StorageUnavailableError):
        GcsImageStorage(_settings()).signed_url("images/a.jpg")


def test_signing_total_timeout_becomes_503(gcs, monkeypatch, caplog):
    storage, _, bucket, _ = gcs
    monkeypatch.setattr(storage_module, "SIGNING_TIMEOUT_SECONDS", 0.2)
    release = threading.Event()

    def slow(**kw):
        release.wait(5)
        return "https://signed.example/slow"

    bucket.blob.return_value.generate_signed_url.side_effect = slow
    started = time.monotonic()
    with pytest.raises(StorageUnavailableError):
        storage.signed_urls([f"images/{i}.jpg" for i in range(20)])
    assert time.monotonic() - started < 2
    assert "category=timeout" in caplog.text
    release.set()


def test_signing_concurrency_is_limited_process_wide(gcs):
    storage, _, bucket, _ = gcs
    active = 0
    peak = 0
    lock = threading.Lock()

    def tracked(**kw):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.02)
        with lock:
            active -= 1
        return "https://signed.example/x"

    bucket.blob.return_value.generate_signed_url.side_effect = tracked
    results = []
    threads = [
        threading.Thread(
            target=lambda n=n: results.append(
                storage.signed_urls([f"images/{n}-{i}.jpg" for i in range(10)])
            )
        )
        for n in range(4)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(results) == 4
    assert 1 < peak <= storage_module.SIGNING_MAX_WORKERS


def test_upload_does_not_overwrite_and_has_no_retry(gcs):
    storage, _, bucket, _ = gcs
    storage.upload("images/a.jpg", b"data", "image/jpeg")
    bucket.blob.assert_called_with("images/a.jpg")
    bucket.blob.return_value.upload_from_string.assert_called_once_with(
        b"data",
        content_type="image/jpeg",
        if_generation_match=0,
        timeout=storage_module.OBJECT_TIMEOUT_SECONDS,
        retry=None,
    )


def test_upload_failure_becomes_503(gcs, caplog):
    from google.api_core.exceptions import Forbidden

    storage, _, bucket, _ = gcs
    bucket.blob.return_value.upload_from_string.side_effect = Forbidden(SECRET_BODY)
    with pytest.raises(StorageUnavailableError):
        storage.upload("images/a.jpg", b"data", "image/jpeg")
    _assert_safe_logs(caplog)
    assert "code=403" in caplog.text


def test_delete_ignores_missing_object_and_converts_errors(gcs):
    from google.api_core.exceptions import NotFound, ServiceUnavailable

    storage, _, bucket, _ = gcs
    blob = bucket.blob.return_value
    blob.delete.side_effect = NotFound("gone")
    storage.delete("images/a.jpg")
    blob.delete.assert_called_with(timeout=storage_module.OBJECT_TIMEOUT_SECONDS, retry=None)
    blob.delete.side_effect = ServiceUnavailable(SECRET_BODY)
    with pytest.raises(StorageUnavailableError):
        storage.delete("images/a.jpg")
