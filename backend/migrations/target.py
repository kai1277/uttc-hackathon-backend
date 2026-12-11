"""Alembic の接続先を選ぶ。誤った DB に接続する前に止めることが目的。

    alembic -x target=local upgrade head      # ローカルの docker compose DB（通常はこれ）
    alembic -x target=settings upgrade head   # アプリの設定（DATABASE_URL / Cloud SQL）。
                                              # 別途承認された手順でのみ使う

- target の指定は必須。省略時は接続せずに停止する。
- target=local はシェルの DATABASE_URL・backend/.env・INSTANCE_CONNECTION_NAME を一切使わない。
  docker-compose.yml の設定（下の LOCAL_COMPOSE_DB）から接続先を組み立てる。
  `-x db_url=...` で明示した場合も、Compose の設定と一致することを Engine 生成前に検証する。
- 接続 URL やパスワードはログ・エラーメッセージに出さない。
"""

from collections.abc import Callable, Mapping

from sqlalchemy.engine import URL, make_url

# docker-compose.yml の db サービスと一致させること（tests/test_migration_target.py で検証）
LOCAL_COMPOSE_DB = {
    "user": "postgres",
    "password": "postgres",
    "port": 5432,
    "database": "furima",
}
LOCAL_DRIVERS = {"postgresql+psycopg"}
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
TARGETS = ("local", "settings")


class MigrationTargetError(RuntimeError):
    """接続先が不正・不足しているときの例外。メッセージに URL や秘密値を含めない。"""


def local_compose_url(host: str = "localhost") -> URL:
    return URL.create(
        "postgresql+psycopg",
        username=LOCAL_COMPOSE_DB["user"],
        password=LOCAL_COMPOSE_DB["password"],
        host=host,
        port=LOCAL_COMPOSE_DB["port"],
        database=LOCAL_COMPOSE_DB["database"],
    )


def validate_local_url(url: URL) -> None:
    """ローカルの Compose DB を指していることを確認する（接続はしない）。"""
    problems = []
    if url.drivername not in LOCAL_DRIVERS:
        problems.append("driver")
    if url.host not in LOCAL_HOSTS:
        problems.append("host")
    if url.port != LOCAL_COMPOSE_DB["port"]:
        problems.append("port")
    if url.database != LOCAL_COMPOSE_DB["database"]:
        problems.append("database")
    if url.username != LOCAL_COMPOSE_DB["user"]:
        problems.append("user")
    if url.query:  # ?host=/cloudsql/... などの Unix ソケット指定を拒否する
        problems.append("query")
    if problems:
        raise MigrationTargetError(
            "target=local の接続先が docker compose のローカル DB と一致しません"
            f"（不一致: {', '.join(problems)}）。接続せずに停止しました。"
        )


def _parse_url(raw: str, label: str) -> URL:
    """URL を解釈する。失敗時は元の例外（URL やパスワードを含み得る）を出さず固定文言にする。"""
    try:
        return make_url(raw)
    except Exception:  # noqa: BLE001  ArgumentError / ValueError（不正なポート等）
        raise MigrationTargetError(
            f"{label} を解釈できません。接続せずに停止しました。"
        ) from None


def resolve_database_url(
    x_args: Mapping[str, str],
    settings_url: Callable[[], str | None],
) -> URL:
    """-x 引数から接続先を決める。Engine を作る前に呼ぶ。"""
    target = x_args.get("target")
    if target not in TARGETS:
        raise MigrationTargetError(
            "接続先を明示してください: `alembic -x target=local ...`（ローカル DB）。"
            "接続せずに停止しました。"
        )

    if target == "local":
        raw = x_args.get("db_url")
        url = _parse_url(raw, "db_url") if raw else local_compose_url()
        validate_local_url(url)
        return url

    if x_args.get("db_url"):
        raise MigrationTargetError("target=settings では db_url を指定できません。")
    try:
        raw = settings_url()
    except Exception:  # noqa: BLE001  設定の検証エラーにも入力値が含まれ得る
        raise MigrationTargetError(
            "target=settings の設定を読み込めません。接続せずに停止しました。"
        ) from None
    if not raw:
        raise MigrationTargetError(
            "target=settings ですが DB の接続先が未設定です。接続せずに停止しました。"
        )
    return _parse_url(raw, "target=settings の DB 接続先")


def local_connect_args(url: URL) -> dict[str, str]:
    """target=local の実際の接続先をループバックアドレスに固定する。

    libpq は PGHOSTADDR などの環境変数で接続先を上書きできるが、明示したパラメーターが
    優先される。host / port / dbname / user / password は URL で明示済みなので、
    hostaddr も検証済みのループバックアドレスで明示し、環境変数の影響を受けないようにする。
    """
    validate_local_url(url)
    return {"hostaddr": "::1" if url.host == "::1" else "127.0.0.1"}


def assert_not_cloud_sql(connection) -> None:  # noqa: ANN001
    """target=local の接続後、マイグレーション前の追加チェック。

    Cloud SQL Auth Proxy が localhost:5432 で待ち受けている場合などに、Cloud SQL へ
    マイグレーションしてしまうのを防ぐ（Cloud SQL には cloudsqlsuperuser ロールがある）。
    """
    from sqlalchemy import text

    found = connection.execute(
        text("SELECT 1 FROM pg_roles WHERE rolname = 'cloudsqlsuperuser'")
    ).first()
    if found is not None:
        raise MigrationTargetError(
            "target=local で接続した DB が Cloud SQL のようです。"
            "マイグレーションせずに停止しました。"
        )
