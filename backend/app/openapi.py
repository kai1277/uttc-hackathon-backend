"""OpenAPI の 422 定義を、実際に返す共通エラー形式（CommonValidationErrorResponse）に合わせる。

FastAPI はパラメーターを持つルートに標準の HTTPValidationError を自動で載せるが、
実際のレスポンスは app.errors の共通形式なので、生成後のスキーマで差し替える。
"""

import json
from typing import Any

from fastapi import FastAPI
from pydantic.json_schema import models_json_schema

from app.schemas.errors import CommonErrorResponse, CommonValidationErrorResponse

_REF_PREFIX = "#/components/schemas/"
_FASTAPI_DEFAULT_SCHEMAS = ("HTTPValidationError", "ValidationError")


def _apply_common_error_schemas(schema: dict[str, Any]) -> None:
    components = schema.setdefault("components", {}).setdefault("schemas", {})
    _, defs = models_json_schema(
        [(CommonErrorResponse, "serialization"), (CommonValidationErrorResponse, "serialization")],
        ref_template=_REF_PREFIX + "{model}",
    )
    for name, definition in defs.get("$defs", {}).items():
        existing = components.get(name)
        # 業務ルーターが共通モデルを参照している状態で同名の別モデルがあると、FastAPI は両方を
        # "<module>__<name>" に改名する。上書きはされないが契約と名前がずれるので、同じく失敗させる
        renamed = any(other.endswith(f"__{name}") for other in components)
        if renamed or (existing is not None and existing != definition):
            # 同名の別モデルを上書きしない（共通モデルは Common* の固有名を使う）
            raise RuntimeError(f"OpenAPI component name conflict: {name}")
        components[name] = definition

    validation_ref = {"$ref": f"{_REF_PREFIX}{CommonValidationErrorResponse.__name__}"}
    for path_item in schema.get("paths", {}).values():
        for operation in path_item.values():
            response = operation.get("responses", {}).get("422")
            if not response:
                continue
            content = response.get("content", {}).get("application/json", {})
            if content.get("schema", {}).get("$ref") == f"{_REF_PREFIX}HTTPValidationError":
                content["schema"] = validation_ref

    # 参照されなくなった FastAPI 標準の 422 スキーマを削除する
    for name in _FASTAPI_DEFAULT_SCHEMAS:
        if name in components:
            rest = {k: v for k, v in schema.items() if k != "components"}
            others = {k: v for k, v in components.items() if k != name}
            if f'"{_REF_PREFIX}{name}"' not in json.dumps([rest, others]):
                del components[name]


def install_common_error_openapi(app: FastAPI) -> None:
    def openapi() -> dict[str, Any]:
        if app.openapi_schema is None:
            schema = FastAPI.openapi(app)  # 生成して app.openapi_schema にキャッシュされる
            _apply_common_error_schemas(schema)
        return app.openapi_schema

    app.openapi = openapi  # type: ignore[method-assign]
