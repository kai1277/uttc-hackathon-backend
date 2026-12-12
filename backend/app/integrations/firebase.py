"""Firebase Authentication 連携（ID トークンの検証）。

Firebase Admin SDK の呼び出しはここに集約する。

- 認証情報は Application Default Credentials（Cloud Run では実行 SA）。キーファイルは使わない。
- 検証対象のプロジェクト ID は設定（FIREBASE_PROJECT_ID、なければ GOOGLE_CLOUD_PROJECT）を
  初期化時に明示して固定する（環境変数による SDK の暗黙の決定に頼らない）。
- 失効確認は行わない（check_revoked=False。docs/api-contract.md §1.3 の制約）。
- FIREBASE_AUTH_EMULATOR_HOST が設定されていたら、検証せずに常に拒否する（503）。
  Emulator は署名のないトークンを受け付けるため（infra/INFRA-01-auth-storage.md §3.6.2）。
- トークン・例外メッセージ・上流の本文はログに出さない（型名と安全な分類のみ）。

認証の依存関数は app.dependencies.auth を使う。
"""

import os
import threading
from typing import Any

from app.config import get_settings
from app.errors import ServiceUnavailableError
from app.safe_logging import logger

EMULATOR_HOST_ENV = "FIREBASE_AUTH_EMULATOR_HOST"
_APP_NAME = "furima-auth"
# Firebase の uid は 1〜128 文字（users.firebase_uid も VARCHAR(128)）
_UID_MAX_LENGTH = 128

_lock = threading.Lock()
_app: Any = None  # firebase_admin.App（import を初回利用時まで遅延させる）


class AuthUnavailableError(ServiceUnavailableError):
    """トークン検証基盤を利用できない（未設定・公開鍵の取得失敗・Emulator 設定の検出など）。"""

    code = "auth_unavailable"


class InvalidTokenError(Exception):
    """利用者側の問題でトークンを受理できない（401）。category はログ用の安全な分類。"""

    def __init__(self, category: str) -> None:
        super().__init__(category)
        self.category = category


def _unavailable(reason: str, exc: BaseException | None = None) -> AuthUnavailableError:
    logger.error(
        "Firebase auth unavailable: category=unavailable reason=%s error_type=%s",
        reason,
        type(exc).__name__ if exc is not None else None,
    )
    return AuthUnavailableError()


def _get_app(project_id: str) -> Any:
    """Firebase アプリを 1 度だけ初期化する（同時の初回リクエストでも二重に初期化しない）。"""
    global _app
    if _app is not None:
        return _app
    with _lock:
        if _app is None:
            import firebase_admin

            # credential を渡さない → ADC（遅延読み込み）。projectId は必ず明示する
            _app = firebase_admin.initialize_app(
                options={"projectId": project_id}, name=_APP_NAME
            )
    return _app


def reset_app() -> None:
    """テスト用: 初期化済みの Firebase アプリを破棄する。"""
    global _app
    with _lock:
        if _app is not None:
            import firebase_admin

            firebase_admin.delete_app(_app)
            _app = None


def verify_id_token(token: str) -> str:
    """Firebase ID トークンを検証し、検証済みの uid を返す。

    - 利用者側の問題（不正・期限切れ・別プロジェクト等）: InvalidTokenError
    - 基盤側の問題（未設定・公開鍵の取得失敗・ADC の取得失敗・Emulator 設定）: AuthUnavailableError
    """
    if os.environ.get(EMULATOR_HOST_ENV):
        # 値は出さない
        raise _unavailable("emulator_env_detected")
    project_id = get_settings().firebase_project_id_or_default
    if not project_id:
        raise _unavailable("not_configured")

    try:
        from firebase_admin import auth

        app = _get_app(project_id)
        decoded = auth.verify_id_token(token, app=app, check_revoked=False)
    except Exception as e:  # noqa: BLE001  例外の型で分類する（メッセージは扱わない）
        raise _classify(e) from None

    uid = decoded.get("uid") if isinstance(decoded, dict) else None
    if not isinstance(uid, str) or not 0 < len(uid) <= _UID_MAX_LENGTH:
        raise InvalidTokenError("invalid")
    return uid


def _classify(exc: Exception) -> Exception:
    from firebase_admin import auth

    # Expired / Revoked は InvalidIdTokenError のサブクラスなので先に判定する
    if isinstance(exc, auth.ExpiredIdTokenError):
        return InvalidTokenError("expired")
    if isinstance(exc, auth.RevokedIdTokenError | auth.UserDisabledError):
        return InvalidTokenError("revoked")
    if isinstance(exc, auth.InvalidIdTokenError):
        return InvalidTokenError("invalid")
    if isinstance(exc, auth.CertificateFetchError):
        return _unavailable("certificate_fetch_failed", exc)
    # 上記以外（ADC の取得失敗・設定不備・想定外の SDK エラー）は基盤側の問題として扱う
    return _unavailable("sdk_error", exc)
