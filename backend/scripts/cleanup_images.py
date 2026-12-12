"""管理者用: 期限切れの未紐付け画像と孤立した GCS オブジェクトの回収。

docs/database-schema.md §9.4・§9.6。

    cd backend
    python -m scripts.cleanup_images              # 確認モード（既定）。何も削除しない
    python -m scripts.cleanup_images --execute    # 実際に削除する

- **既定は確認モード**。`--execute` を付けたときだけ DB 行・GCS オブジェクトを削除する。
- 接続先の DB・バケットはアプリと同じ設定（app.config.Settings / backend/.env）を使う。
  本番の DB・GCS に対する実行は、別途承認された手順でのみ行うこと。
- GCS の一覧取得が必要なため、**管理者の認証情報（ADC）**で実行する
  （Cloud Run の SA には一覧の権限がない）。
- 出力は件数のみ（バケット名・オブジェクト名・接続情報・上流の例外詳細は出力しない）。

処理:
1. 期限切れの未紐付け画像（§9.4）: `expires_at < now - 1 時間` の image_uploads を最大 100 件ずつ
   `DELETE … RETURNING` で削除し、commit の成功を確認できた分だけ GCS から削除する。
   行の削除で処理権を取得するので、同時に行われた商品登録が紐付けた画像は削除しない。
2. 孤立オブジェクト（§9.6）: `images/` 配下で作成から 2 時間以上経過したオブジェクトを 100 件ずつ、
   1 つの SQL 文で item_images・image_uploads の両方を確認し、どちらからも参照されないものだけを
   削除する（世代番号を指定して、確認したオブジェクト以外を消さない）。
   アップロードは GCS への書き込みから DB 登録まで 2 分以内に完了しなければ失敗する
   （app/services/images.py の UPLOAD_DEADLINE_SECONDS）ため、2 時間を超えて参照されていない
   オブジェクトが後から参照されることはない。

終了コード: 0 = 成功 / 1 = 一部失敗 / 2 = 実行しなかった（未設定・設定エラー）
"""

import argparse
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from sqlalchemy.orm import Session

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_NOT_RUN = 2

BATCH_SIZE = 100
# 期限切れから回収までの猶予（商品登録のトランザクションとの境界付近の競合を避ける）
EXPIRED_GRACE = timedelta(hours=1)
# 作成から孤立オブジェクトとして扱うまでの猶予（アップロードの処理期限より十分長い）
ORPHAN_GRACE = timedelta(hours=2)
IMAGE_PREFIX = "images/"
# 1 回の実行で処理するバッチ数の上限（想定外の無限ループを防ぐ）
MAX_BATCHES = 1000


@dataclass(frozen=True)
class StoredObject:
    name: str
    created_at: datetime
    generation: int | None


class AdminBucket(Protocol):
    def list_objects(self, prefix: str) -> Iterable[StoredObject]: ...

    def delete(self, name: str, generation: int | None) -> bool:
        """削除できたら True。既にない・世代が変わっていた場合は False。失敗は例外。"""


@dataclass
class Stats:
    candidates: int = 0
    db_deleted: int = 0
    gcs_deleted: int = 0
    gcs_skipped: int = 0
    failures: int = 0


def cleanup_expired(
    session_factory: Callable[[], Session],
    bucket: AdminBucket | None,
    now: datetime,
    execute: bool,
    batch_size: int = BATCH_SIZE,
) -> Stats:
    from app.repositories import images as images_repo

    before = now - EXPIRED_GRACE
    stats = Stats()
    if not execute:
        with session_factory() as db:
            stats.candidates = images_repo.count_expired(db, before)
        return stats

    for _ in range(MAX_BATCHES):
        with session_factory() as db:
            keys = images_repo.delete_expired(db, before, batch_size)
            if not keys:
                return stats
            try:
                db.commit()
            except Exception:  # noqa: BLE001  成否不明: GCS は削除しない（孤立オブジェクトとして回収）
                stats.failures += 1
                return stats
        stats.candidates += len(keys)
        stats.db_deleted += len(keys)
        _delete_objects(bucket, [(key, None) for key in keys], stats)
        if len(keys) < batch_size:
            return stats
    return stats


def _delete_objects(
    bucket: AdminBucket | None, targets: list[tuple[str, int | None]], stats: Stats
) -> None:
    if bucket is None:
        stats.failures += len(targets)
        return
    for name, generation in targets:
        try:
            if bucket.delete(name, generation):
                stats.gcs_deleted += 1
            else:
                stats.gcs_skipped += 1
        except Exception:  # noqa: BLE001  次回の孤立オブジェクトの回収で再試行される
            stats.failures += 1


def cleanup_orphans(
    session_factory: Callable[[], Session],
    bucket: AdminBucket,
    now: datetime,
    execute: bool,
    batch_size: int = BATCH_SIZE,
) -> Stats:
    from app.repositories import images as images_repo

    cutoff = now - ORPHAN_GRACE
    stats = Stats()
    batch: list[StoredObject] = []

    def flush() -> None:
        if not batch:
            return
        with session_factory() as db:
            referenced = images_repo.referenced_keys(db, [obj.name for obj in batch])
        orphans = [obj for obj in batch if obj.name not in referenced]
        stats.candidates += len(orphans)
        if execute:
            _delete_objects(bucket, [(obj.name, obj.generation) for obj in orphans], stats)
        batch.clear()

    for obj in bucket.list_objects(IMAGE_PREFIX):
        if not obj.name.startswith(IMAGE_PREFIX) or obj.created_at >= cutoff:
            continue
        batch.append(obj)
        if len(batch) >= batch_size:
            flush()
    flush()
    return stats


class GcsAdminBucket:
    """管理者の ADC で GCS を操作する（一覧・世代指定の削除）。"""

    def __init__(self, bucket_name: str) -> None:
        import google.auth
        from google.cloud import storage

        credentials, project = google.auth.default(
            scopes=["https://www.googleapis.com/auth/cloud-platform"]
        )
        self._client = storage.Client(credentials=credentials, project=project)
        self._bucket = self._client.bucket(bucket_name)

    def list_objects(self, prefix: str) -> Iterable[StoredObject]:
        for blob in self._client.list_blobs(self._bucket, prefix=prefix, timeout=60):
            yield StoredObject(blob.name, blob.time_created, blob.generation)

    def delete(self, name: str, generation: int | None) -> bool:
        from google.api_core.exceptions import NotFound, PreconditionFailed

        kwargs: dict[str, Any] = {"timeout": 30, "retry": None}
        if generation is not None:
            kwargs["if_generation_match"] = generation
        try:
            self._bucket.blob(name).delete(**kwargs)
        except (NotFound, PreconditionFailed):
            return False
        return True


def _print_stats(label: str, stats: Stats, execute: bool) -> None:
    if execute:
        print(
            f"{label}: 対象 {stats.candidates} 件 / DB 削除 {stats.db_deleted} 件 / "
            f"GCS 削除 {stats.gcs_deleted} 件 / スキップ {stats.gcs_skipped} 件 / "
            f"失敗 {stats.failures} 件"
        )
    else:
        print(f"{label}: 削除対象 {stats.candidates} 件（確認モードのため削除していません）")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.cleanup_images",
        description="期限切れ・孤立した商品画像を回収する（管理者用。既定は確認モード）。",
    )
    parser.add_argument(
        "--execute", action="store_true", help="実際に削除する（指定しなければ件数の確認のみ）"
    )
    parser.add_argument(
        "--skip-orphans", action="store_true", help="孤立オブジェクトの確認・回収を行わない"
    )
    args = parser.parse_args(argv)

    from app.config import get_settings
    from app.db import get_session_factory

    try:
        settings = get_settings()
        factory = get_session_factory()
    except Exception:  # noqa: BLE001  検証エラーには設定値が含まれ得るので出力しない
        print("NG: 設定を読み込めませんでした（環境変数 / backend/.env を確認してください）。")
        return EXIT_NOT_RUN
    if factory is None:
        print("NG: データベースが未設定です。")
        return EXIT_NOT_RUN
    if not settings.gcs_bucket_name:
        print("NG: GCS_BUCKET_NAME が未設定です。")
        return EXIT_NOT_RUN

    mode = "削除モード" if args.execute else "確認モード（削除しません）"
    print(f"画像の回収を開始します: {mode}")
    now = datetime.now(UTC)
    try:
        bucket: AdminBucket = GcsAdminBucket(settings.gcs_bucket_name)
        expired = cleanup_expired(factory, bucket, now, args.execute)
        _print_stats("期限切れの未紐付け画像", expired, args.execute)
        failures = expired.failures
        if not args.skip_orphans:
            orphans = cleanup_orphans(factory, bucket, now, args.execute)
            _print_stats("孤立オブジェクト", orphans, args.execute)
            failures += orphans.failures
    except Exception as e:  # noqa: BLE001  例外メッセージには接続情報・上流の本文が含まれ得る
        print(f"NG: 回収処理に失敗しました（{type(e).__name__}）。")
        return EXIT_FAILED
    return EXIT_FAILED if failures else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
