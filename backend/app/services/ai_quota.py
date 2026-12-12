"""AI の利用回数・費用制限（AI-01-L）。

利用枠の確保（reserve）は、すべての AI 機能で同じ排他制御を使い、1 つのトランザクションで行う:

1. advisory lock（全インスタンス共通の 1 キー）を取得する
2. ロック取得後に基準時刻（DB の clock_timestamp()）を確定する
3〜5. ユーザーの直近 60 秒・ユーザーの UTC 当日・サービス全体の UTC 当日の件数を確認する
6. すべて上限未満なら利用履歴を 1 行追加する
7. commit する（ロックも解放される）

Gemini は commit の後（ロック・DB 接続を手放した後）に呼ぶ。確保に失敗した場合は呼ばない。
確保した利用枠は、Gemini の呼び出しが失敗しても返却しない（費用の上限を優先する）。
"""

import math
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from fastapi import status
from sqlalchemy.orm import Session

from app.config import Settings
from app.errors import AppError
from app.repositories import ai_usage as ai_usage_repo
from app.safe_logging import logger

USER_WINDOW = timedelta(seconds=60)
ONE_DAY = timedelta(days=1)


class RateLimitExceededError(AppError):
    """利用回数の上限に達した（429 rate_limit_exceeded）。Retry-After ヘッダーを付ける。

    どの上限に達したか・件数・他ユーザーの利用状況は公開しない（details は null）。
    """

    status_code = status.HTTP_429_TOO_MANY_REQUESTS
    code = "rate_limit_exceeded"
    message = "AI の利用回数の上限に達しました。時間をおいて再度お試しください"

    def __init__(self, retry_after_seconds: int) -> None:
        super().__init__()
        self.retry_after_seconds = retry_after_seconds
        self.headers = {"Retry-After": str(retry_after_seconds)}


@dataclass(frozen=True)
class AiQuotaLimits:
    user_per_minute: int
    user_per_day: int
    global_per_day: int

    @classmethod
    def from_settings(cls, settings: Settings) -> "AiQuotaLimits":
        return cls(
            user_per_minute=settings.ai_rate_limit_user_per_minute,
            user_per_day=settings.ai_rate_limit_user_per_day,
            global_per_day=settings.ai_rate_limit_global_per_day,
        )


def reserve(db: Session, user_id: uuid.UUID, limits: AiQuotaLimits) -> None:
    """利用枠を 1 回分確保して commit する。上限に達していれば RateLimitExceededError。

    呼び出し時点でトランザクションが始まっていないこと（ロックをトランザクションの最初に取り、
    ロック取得前のスナップショットで判定しないため）。未確定の変更を巻き込まないよう、
    ここで暗黙に commit / rollback はしない。
    """
    if db.in_transaction():
        raise RuntimeError("AI quota reservation must start its own transaction")
    try:
        ai_usage_repo.lock_quota(db)
        now = ai_usage_repo.current_time(db)
        retry_after, scopes = _retry_after(db, user_id, limits, now)
        if retry_after is not None:
            db.rollback()  # 何も書いていない。ロックを解放する（超過したリクエストは数えない）
            logger.info(
                "AI quota exceeded: scopes=%s retry_after=%s", ",".join(scopes), retry_after
            )
            raise RateLimitExceededError(retry_after)
        ai_usage_repo.add(db, user_id, now)
        db.commit()
    except BaseException:
        # DB エラー等でもロックをすぐに解放する（Gemini は呼ばれない）
        db.rollback()
        raise


def _retry_after(
    db: Session, user_id: uuid.UUID, limits: AiQuotaLimits, now: datetime
) -> tuple[int | None, list[str]]:
    """超過している上限のすべてが解除されるまでの秒数（切り上げ、1 以上）と、超過した上限の種別。

    - 直近 60 秒: 時刻 t の利用は t + 60 秒の時点で数えなくなる（窓は (now - 60 秒, now]）。
      件数が上限 n 以上なら、古い順で (件数 - n) 番目の利用が窓から外れると 1 回使える。
    - 日次: UTC の当日 0 時以降の件数。翌日の UTC 0 時に解除される。
    """
    waits: list[timedelta] = []
    scopes: list[str] = []

    minute_after = now - USER_WINDOW
    minute_count = ai_usage_repo.count_user_after(db, user_id, minute_after)
    if minute_count >= limits.user_per_minute:
        released_by = ai_usage_repo.user_event_time_after(
            db, user_id, minute_after, minute_count - limits.user_per_minute
        )
        # 件数の確認と同じロック内なので None にはならない（念のため窓の長さで代用する）
        waits.append((released_by + USER_WINDOW - now) if released_by else USER_WINDOW)
        scopes.append("user_minute")

    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    until_next_day = day_start + ONE_DAY - now
    if ai_usage_repo.count_since(db, day_start, user_id=user_id) >= limits.user_per_day:
        waits.append(until_next_day)
        scopes.append("user_day")
    if ai_usage_repo.count_since(db, day_start) >= limits.global_per_day:
        waits.append(until_next_day)
        scopes.append("global_day")

    if not waits:
        return None, scopes
    return max(1, math.ceil(max(waits).total_seconds())), scopes
