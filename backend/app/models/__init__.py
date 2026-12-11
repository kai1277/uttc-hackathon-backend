"""SQLAlchemy ORM モデル。

新しいモデルを追加したら、ここで import して Base.metadata に登録すること
（Alembic の autogenerate は app.models を import してテーブル定義を検出する）。
業務テーブルの追加は DB スキーマ変更にあたるため、事前に承認を得ること。
"""

from app.db import Base

__all__ = ["Base"]
