"""商品画像の保存先（非公開 GCS バケット）。GCS の操作はこのモジュールに集約する。

docs/architecture.md §4.3・infra/INFRA-01-auth-storage.md §4.3・§5.3・§6.2:

- 認証は ADC（サービスアカウントキーを置かない）。署名は IAM の signBlob を使う
  （秘密鍵を持つ認証情報ならそのまま署名する）。
- バケットは `client.bucket(name)` で参照する
  （`get_bucket()` は storage.buckets.get が必要なので使わない）。
- アップロードは `if_generation_match=0`（同名のオブジェクトがあれば失敗。上書きしない）。
- 署名付き URL は V4・GET のみ・有効期限は `IMAGE_SIGNED_URL_TTL_SECONDS`（本番 900 秒）。
- **閲覧権限の確認は呼び出し側（services）の責務**。閲覧できない画像に対して signed_url を呼ばない。
- URL・アクセストークン・署名・上流のエラー本文はログに出さない（型名・分類・ステータスのみ）。
- GCS / IAM の失敗は 503 `storage_unavailable` に変換する。自動リトライはしない。
- 署名はプロセス全体で同時実行数を制限し（専用のスレッドプール）、待ち時間・トークン更新・
  signBlob を含めた全体の処理時間に上限を設ける（超えたら 503）。
- 署名結果のキャッシュは導入していない（INFRA-01 §6.4 の計測後に判断）。

テストでは `app.dependency_overrides[get_image_storage] = lambda: fake` で差し替える
（tests/items_helpers.py の FakeImageStorage）。
"""

import functools
import threading
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import timedelta
from functools import lru_cache
from typing import Annotated, Any, Protocol

from fastapi import Depends

from app.config import Settings, get_settings
from app.errors import ServiceUnavailableError
from app.safe_logging import classify_exception, logger

# GCS のオブジェクト操作（アップロード・削除）1 回あたりのタイムアウト（秒）。リトライしない
OBJECT_TIMEOUT_SECONDS = 30
# 1 回の呼び出し（1 レスポンス分の URL）の署名全体の上限（秒）。
# 待ち時間・トークン更新・signBlob を含む
SIGNING_TIMEOUT_SECONDS = 10
# signBlob・トークン更新の HTTP 呼び出し 1 回あたりのタイムアウト（秒）
IAM_REQUEST_TIMEOUT_SECONDS = 5
# プロセス全体での署名の同時実行数（INFRA-01 §5.3・§6.2）
SIGNING_MAX_WORKERS = 8

_SCOPES = ["https://www.googleapis.com/auth/cloud-platform"]


class StorageUnavailableError(ServiceUnavailableError):
    code = "storage_unavailable"


class ImageStorage(Protocol):
    def upload(self, storage_key: str, data: bytes, content_type: str) -> None:
        """新しいオブジェクトとして保存する（同名のオブジェクトがあれば失敗。上書きしない）。"""

    def delete(self, storage_key: str) -> None:
        """オブジェクトを削除する（存在しなければ何もしない）。"""

    def signed_url(self, storage_key: str) -> str:
        """V4・GET の署名付き URL。閲覧権限の確認は呼び出し側で済ませておくこと。"""

    def signed_urls(self, storage_keys: Sequence[str]) -> dict[str, str]:
        """複数の署名付き URL（storage_key → URL）。1 つでも失敗すれば 503。"""


def _log_failure(operation: str, exc: BaseException) -> None:
    # str(exc) には上流の応答本文（signBlob のエラー等）が含まれ得るので出さない
    fields = classify_exception(exc)
    logger.error(
        "Storage operation failed: operation=%s error_type=%s category=%s code=%s status=%s",
        operation,
        fields["error_type"],
        fields["category"],
        fields.get("upstream_code"),
        fields.get("upstream_status"),
    )


_SIGN_EXECUTOR = ThreadPoolExecutor(
    max_workers=SIGNING_MAX_WORKERS, thread_name_prefix="gcs-sign"
)


class _IamSigningCredentials:
    """IAM の signBlob で署名する認証情報（google.auth.credentials.Signing として振る舞う）。

    signBlob の HTTP 呼び出し（とトークン更新）には IAM_REQUEST_TIMEOUT_SECONDS を必ず付ける
    （google-cloud-storage 既定の signBlob 呼び出しは
    タイムアウト 120 秒・リトライ最大約 120 秒のため使わない）。
    """

    def __init__(self, credentials: Any, email: str) -> None:
        from google.auth import iam
        from google.auth.transport.requests import Request

        request = functools.partial(Request(), timeout=IAM_REQUEST_TIMEOUT_SECONDS)
        self._signer = iam.Signer(request, credentials, email)
        self._email = email

    def sign_bytes(self, message: bytes) -> bytes:
        return self._signer.sign(message)

    @property
    def signer_email(self) -> str:
        return self._email

    @property
    def signer(self) -> Any:
        return self._signer


def _register_signing_type() -> None:
    from google.auth import credentials as ga_credentials

    ga_credentials.Signing.register(_IamSigningCredentials)


class GcsImageStorage:
    """GCS 実装。クライアントは初回利用時に 1 回だけ作り、使い回す。"""

    def __init__(self, settings: Settings) -> None:
        self._bucket_name = settings.gcs_bucket_name
        self._signing_sa = settings.gcs_signing_service_account
        self._ttl = timedelta(seconds=settings.image_signed_url_ttl_seconds)
        self._init_lock = threading.Lock()  # クライアントの初期化（ネットワーク通信なし）
        self._token_lock = threading.Lock()  # トークン更新（待ち時間に上限を付けて取得する）
        self._credentials: Any = None
        self._bucket: Any = None
        self._iam_signer: _IamSigningCredentials | None = None

    # ------------------------------------------------------------------ 初期化
    def _get_bucket(self) -> Any:
        if not self._bucket_name:
            raise StorageUnavailableError()
        with self._init_lock:
            if self._bucket is None:
                import google.auth
                from google.cloud import storage

                credentials, project = google.auth.default(scopes=_SCOPES)
                client = storage.Client(credentials=credentials, project=project)
                self._credentials = credentials
                self._bucket = client.bucket(self._bucket_name)  # API を呼ばない
            return self._bucket

    def _signing_credentials(self) -> Any:
        """署名に使う認証情報。秘密鍵があればそのまま（None）、なければ IAM で署名する。"""
        from google.auth import credentials as ga_credentials
        from google.auth.transport.requests import Request

        if isinstance(self._credentials, ga_credentials.Signing) and not self._signing_sa:
            return None
        if not self._token_lock.acquire(timeout=SIGNING_TIMEOUT_SECONDS):
            raise TimeoutError("token lock wait exceeded")
        try:
            if not self._credentials.valid:  # 期限切れ時だけ更新する
                request = functools.partial(Request(), timeout=IAM_REQUEST_TIMEOUT_SECONDS)
                self._credentials.refresh(request)
            email = self._signing_sa or getattr(self._credentials, "service_account_email", None)
            if not email or email == "default":
                # Compute の認証情報は refresh 前は "default"。署名者を特定できない
                raise RuntimeError("signing identity unavailable")
            if self._iam_signer is None or self._iam_signer.signer_email != email:
                _register_signing_type()
                self._iam_signer = _IamSigningCredentials(self._credentials, email)
            return self._iam_signer
        finally:
            self._token_lock.release()

    # ------------------------------------------------------------------ 操作
    def upload(self, storage_key: str, data: bytes, content_type: str) -> None:
        try:
            blob = self._get_bucket().blob(storage_key)
            blob.upload_from_string(
                data,
                content_type=content_type,
                if_generation_match=0,
                timeout=OBJECT_TIMEOUT_SECONDS,
                retry=None,
            )
        except StorageUnavailableError:
            raise
        except Exception as e:  # noqa: BLE001
            _log_failure("upload", e)
            raise StorageUnavailableError() from None

    def delete(self, storage_key: str) -> None:
        try:
            from google.api_core.exceptions import NotFound

            try:
                self._get_bucket().blob(storage_key).delete(
                    timeout=OBJECT_TIMEOUT_SECONDS, retry=None
                )
            except NotFound:
                return
        except StorageUnavailableError:
            raise
        except Exception as e:  # noqa: BLE001
            _log_failure("delete", e)
            raise StorageUnavailableError() from None

    def _sign_one(self, storage_key: str) -> str:
        bucket = self._get_bucket()
        kwargs: dict[str, Any] = {"version": "v4", "method": "GET", "expiration": self._ttl}
        signing = self._signing_credentials()
        if signing is not None:
            kwargs["credentials"] = signing
        return bucket.blob(storage_key).generate_signed_url(**kwargs)

    def signed_url(self, storage_key: str) -> str:
        return self.signed_urls([storage_key])[storage_key]

    def signed_urls(self, storage_keys: Sequence[str]) -> dict[str, str]:
        keys = list(dict.fromkeys(storage_keys))
        if not keys:
            return {}
        if not self._bucket_name:
            raise StorageUnavailableError()
        futures = {_SIGN_EXECUTOR.submit(self._sign_one, key): key for key in keys}
        done, pending = wait(futures, timeout=SIGNING_TIMEOUT_SECONDS)
        if pending:
            # 未開始のものは取り消す。
            # 実行中のものは終わるまでワーカーを占有する（同時実行数の上限内）
            for f in pending:
                f.cancel()
            logger.error(
                "Storage operation failed: operation=sign category=timeout pending=%s total=%s",
                len(pending),
                len(keys),
            )
            raise StorageUnavailableError()
        urls: dict[str, str] = {}
        for future, key in futures.items():
            exc = future.exception()
            if exc is not None:
                if not isinstance(exc, StorageUnavailableError):
                    _log_failure("sign", exc)
                raise StorageUnavailableError() from None
            urls[key] = future.result()
        return urls


@lru_cache
def _cached_storage(bucket: str | None, signer: str | None, ttl: int) -> GcsImageStorage:
    settings = get_settings()
    return GcsImageStorage(settings)


def get_image_storage() -> ImageStorage:
    """画像ストレージ。未設定（GCS_BUCKET_NAME なし）でも起動でき、利用時に 503 になる。"""
    s = get_settings()
    return _cached_storage(
        s.gcs_bucket_name, s.gcs_signing_service_account, s.image_signed_url_ttl_seconds
    )


def clear_storage_cache() -> None:
    """テスト用: キャッシュ済みのクライアントを破棄する。"""
    _cached_storage.cache_clear()


ImageStorageDep = Annotated[ImageStorage, Depends(get_image_storage)]
