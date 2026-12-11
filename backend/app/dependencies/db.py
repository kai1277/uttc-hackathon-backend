from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends
from sqlalchemy.orm import Session

from app.db import get_session_factory
from app.errors import ServiceUnavailableError


def get_db() -> Iterator[Session]:
    """リクエスト単位の DB Session を提供する。

    commit は services が明示的に行う。例外時は rollback し、最後に必ず close する。
    """
    factory = get_session_factory()
    if factory is None:
        raise ServiceUnavailableError(
            "データベースに接続できません", code="database_unavailable"
        )
    db = factory()
    try:
        yield db
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


DbSession = Annotated[Session, Depends(get_db)]
