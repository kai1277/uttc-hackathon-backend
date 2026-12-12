"""docs/openapi.yaml と docs/*.md の契約検証（外部サービスに接続しない）。成功 0 / 失敗 1。"""
import json
import pathlib
import re
import sys

import yaml
from openapi_spec_validator import validate
from openapi_schema_validator import OAS31Validator
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

ROOT = pathlib.Path(__file__).resolve().parents[2]
ALLOWED = set("""$schema $id $ref $anchor $dynamicRef $dynamicAnchor $defs $comment $vocabulary type enum const
multipleOf maximum exclusiveMaximum minimum exclusiveMinimum maxLength minLength pattern maxItems minItems
uniqueItems maxContains minContains contains maxProperties minProperties required dependentRequired properties
patternProperties additionalProperties propertyNames unevaluatedProperties unevaluatedItems items prefixItems
allOf anyOf oneOf not if then else dependentSchemas title description default deprecated readOnly writeOnly
examples format contentEncoding contentMediaType contentSchema discriminator xml externalDocs example""".split())
AUTH_STATUS = {"none": set(), "optional": {"401", "403", "503"}, "required": {"401", "403", "503"},
               "registration": {"401", "409", "503"}}
MD_AUTH = {"不要": "none", "任意": "optional", "必須": "required", "登録": "registration"}

class DupLoader(yaml.SafeLoader):
    pass
def _map(loader, node, deep=False):
    keys = set()
    for k, _ in node.value:
        key = loader.construct_object(k, deep=deep)
        if key in keys:
            raise yaml.constructor.ConstructorError(None, None, f"重複キー: {key!r}", k.start_mark)
        keys.add(key)
    return loader.construct_mapping(node, deep)
DupLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _map)

def check(spec_text, md_text, errs):
    try:
        spec = yaml.load(spec_text, Loader=DupLoader)
    except yaml.YAMLError as e:
        errs.append(f"YAML: {e}")
        return
    try:
        validate(spec)
    except Exception as e:  # noqa: BLE001
        errs.append(f"OpenAPI 3.1: {str(e).splitlines()[0]}")
    reg = Registry().with_resource("urn:spec", Resource.from_contents(spec, default_specification=DRAFT202012))

    def resolve(ref, where):
        node = spec
        for p in ref[2:].split("/"):
            if not isinstance(node, dict) or p not in node:
                errs.append(f"$ref 未解決: {ref} ({where})")
                return None
            node = node[p]
        return node

    def walk_schema(s, where):
        if not isinstance(s, dict):
            errs.append(f"スキーマがオブジェクトでない: {where}")
            return
        for k, v in s.items():
            if k not in ALLOWED and not k.startswith("x-"):
                errs.append(f"未知のスキーマキーワード {k!r}: {where}")
            if k == "$ref":
                resolve(v, where)
            elif k in ("properties", "patternProperties", "$defs"):
                for n, sub in (v or {}).items():
                    walk_schema(sub, f"{where}.{k}.{n}")
            elif k in ("items", "not", "additionalProperties", "contains", "if", "then", "else") and isinstance(v, dict):
                walk_schema(v, f"{where}.{k}")
            elif k in ("allOf", "anyOf", "oneOf", "prefixItems"):
                for i, sub in enumerate(v):
                    walk_schema(sub, f"{where}.{k}[{i}]")

    def validate_value(schema, value, where):
        sch = {"$ref": "urn:spec#" + schema["$ref"][1:]} if "$ref" in schema else schema
        try:
            for e in OAS31Validator(sch, registry=reg, format_checker=OAS31Validator.FORMAT_CHECKER).iter_errors(value):
                errs.append(f"例がスキーマに不一致 {where}: {e.message}")
                break
        except Exception as e:  # noqa: BLE001  未解決の $ref など
            errs.append(f"例を検証できない {where}: {type(e).__name__}")
        for s in re.findall(r'"(\d{4}-\d{2}-\d{2}T[^"]*)"', json.dumps(value)):
            if not s.endswith("Z"):
                errs.append(f"日時が UTC（Z）でない {where}: {s}")

    comps = spec.get("components", {})
    for n, s in comps.get("schemas", {}).items():
        walk_schema(s, f"components.schemas.{n}")
    for n, p in comps.get("parameters", {}).items():
        walk_schema(p.get("schema", {}), f"components.parameters.{n}")

    def deref(o):
        while isinstance(o, dict) and "$ref" in o:
            o = resolve(o["$ref"], "response") or {}
        return o

    op_ids, ops = set(), {}
    prov_ops = set()
    for path, item in spec.get("paths", {}).items():
        for m, op in item.items():
            key = (m.upper(), path)
            ops[key] = op
            where = f"{m.upper()} {path}"
            oid = op.get("operationId")
            if oid in op_ids:
                errs.append(f"operationId 重複: {oid}")
            op_ids.add(oid)
            for p in op.get("parameters", []):
                p = deref(p)
                walk_schema(p.get("schema", {}), f"{where} param {p.get('name')}")
            auth = op.get("x-auth")
            sec = op.get("security")
            if auth not in AUTH_STATUS:
                errs.append(f"x-auth がない・不正: {where}")
            else:
                exp_sec = {"none": [], "optional": [{}, {"firebaseBearer": []}]}.get(auth, [{"firebaseBearer": []}])
                if sec != exp_sec:
                    errs.append(f"security が x-auth={auth} と不一致: {where}")
                codes = set(op.get("responses", {}))
                miss = AUTH_STATUS[auth] - codes
                if miss:
                    errs.append(f"x-auth={auth} に必要なレスポンス {sorted(miss)} がない: {where}")
                if auth == "none" and "401" in codes:
                    errs.append(f"認証不要なのに 401 がある: {where}")
                if auth == "registration" and "403" in codes:
                    errs.append(f"登録 API に 403 がある: {where}")
                if "401" in codes and "WWW-Authenticate" not in deref(op["responses"]["401"]).get("headers", {}):
                    errs.append(f"401 に WWW-Authenticate がない: {where}")
            if path.startswith("/api") and "503" not in op.get("responses", {}):
                errs.append(f"業務 API に 503 がない: {where}")
            if op.get("x-contract-status") == "provisional":
                prov_ops.add(key)
            bodies = [("request", op["requestBody"])] if "requestBody" in op else []
            bodies += [(st, deref(r)) for st, r in op.get("responses", {}).items()]
            for label, b in bodies:
                for mt, media in (b.get("content") or {}).items():
                    sch = media.get("schema", {})
                    walk_schema(sch, f"{where} {label} {mt}")
                    if "example" in media:
                        validate_value(sch, media["example"], f"{where} {label}")
                    for en, ex in (media.get("examples") or {}).items():
                        validate_value(sch, ex.get("value"), f"{where} {label} examples.{en}")

    # Markdown のエンドポイント一覧との対応
    rows = re.findall(r"^\| ([A-Z]\d+) \| (GET|POST|PATCH|DELETE) \| `(/api[^`]+)` \| ([^|]+) \|[^|]*\|[^|]*\| ([^|]+) \|", md_text, re.M)
    md_ops = {(m, p): (a.strip(), s.strip()) for _, m, p, a, s in rows}
    api_ops = {k for k in ops if k[1].startswith("/api")}
    for k in sorted(set(md_ops) ^ api_ops):
        errs.append(f"api-contract.md の一覧と OpenAPI が不一致: {k}")
    for k, (a, s) in md_ops.items():
        if k not in ops:
            continue
        if MD_AUTH.get(a) != ops[k].get("x-auth"):
            errs.append(f"認証の区分が不一致 {k}: md={a} x-auth={ops[k].get('x-auth')}")
        if (s == "暫定") != (k in prov_ops):
            errs.append(f"確定/暫定の区分が不一致 {k}: md={s}")
    for k in prov_ops:
        if not (k[1].startswith("/api/ai/") or k[1].endswith("/similar")):
            errs.append(f"AI・ML 以外が暫定: {k}")

    # Markdown の JSON 例
    for m in re.finditer(r"(?:<!-- schema: (\w+) -->\n)?```json\n(.*?)```", md_text, re.S):
        try:
            val = json.loads(m.group(2))
        except json.JSONDecodeError as e:
            errs.append(f"api-contract.md の JSON 例が不正: {e}")
            continue
        if m.group(1):
            if m.group(1) not in comps.get("schemas", {}):
                errs.append(f"api-contract.md の schema 注記が未定義: {m.group(1)}")
            else:
                validate_value({"$ref": f"#/components/schemas/{m.group(1)}"}, val, f"api-contract.md {m.group(1)}")

    # 既存の共通エラーモデル・ヘルスチェックとの整合
    sys.path.insert(0, str(ROOT / "backend"))
    try:
        from pydantic.json_schema import models_json_schema
        from app.schemas.errors import CommonErrorResponse, CommonValidationErrorResponse
        from app.routers import health
    except Exception as e:  # noqa: BLE001
        errs.append(f"backend を import できない（backend/requirements-dev.txt を入れた venv で実行）: {type(e).__name__}")
        return
    def norm(o):
        if isinstance(o, dict):
            return {k: norm(v) for k, v in o.items() if k not in ("title", "description", "default", "examples")}
        if isinstance(o, list):
            return [norm(x) for x in o]
        return o
    _, defs = models_json_schema([(CommonErrorResponse, "serialization"), (CommonValidationErrorResponse, "serialization")],
                                 ref_template="#/components/schemas/{model}")
    for n, d in defs["$defs"].items():
        if norm(d) != norm(comps.get("schemas", {}).get(n)):
            errs.append(f"共通エラーモデル {n} が app/schemas/errors.py と不一致")
    expect = {("/health", "200"): {"status": "ok", "detail": "FastAPI on Cloud Run is running"},
              ("/health/db", "200"): health.DB_AVAILABLE, ("/health/db", "503"): health.DB_UNAVAILABLE,
              ("/health/gemini", "200"): health.GEMINI_CONFIGURED, ("/health/gemini", "503"): health.GEMINI_NOT_CONFIGURED}
    for (p, st), val in expect.items():
        got = spec.get("paths", {}).get(p, {}).get("get", {}).get("responses", {}).get(st, {})
        if got.get("content", {}).get("application/json", {}).get("example") != val:
            errs.append(f"ヘルスチェックの契約が既存実装と不一致: GET {p} {st}")

MUTATIONS = [  # (説明, openapi への置換, md への置換)
    ("重複キー", ("  /api/me:\n", "  /api/me:\n    x-dup: 1\n    x-dup: 2\n"), None),
    ("description のカンマ誤記", ('description: "エラー種別（例: missing, int_parsing, invalid_value）"', "description: エラー種別（例 missing, int_parsing, invalid_value）"), None),
    ("例の型不一致", ("price: 3200\n                status: listed", 'price: "3200"\n                status: listed'), None),
    ("UUID 形式", ("id: 8d0e7a52-1f7c-4a0b-9f45-2b1c3d4e5f60\n                display_name: たろう\n                created_at", "id: not-a-uuid\n                display_name: たろう\n                created_at"), None),
    ("日時が UTC でない", ('expires_at: "2026-12-13T03:18:00Z"', 'expires_at: "2026-12-13T12:18:00+09:00"'), None),
    ("$ref 未解決", ('{ $ref: "#/components/schemas/UserMe" }', '{ $ref: "#/components/schemas/NoSuch" }'), None),
    ("認証マトリクス（401 欠落）", ('      operationId: get_me\n      summary: 自分の情報\n      x-auth: required\n      security:\n        - firebaseBearer: []\n      responses:\n        "200":\n          description: OK\n          content:\n            application/json:\n              schema: { $ref: "#/components/schemas/UserMe" }\n        "401": { $ref: "#/components/responses/Unauthorized" }\n', '      operationId: get_me\n      summary: 自分の情報\n      x-auth: required\n      security:\n        - firebaseBearer: []\n      responses:\n        "200":\n          description: OK\n          content:\n            application/json:\n              schema: { $ref: "#/components/schemas/UserMe" }\n'), None),
    ("暫定の区分", None, ("| M3 | GET | `/api/items/{item_id}/similar` | 不要 | 誰でも | ML-02 | 暫定 |", "| M3 | GET | `/api/items/{item_id}/similar` | 不要 | 誰でも | ML-02 | 確定 |")),
    ("Markdown と OpenAPI の不一致", None, ("| T3 | GET |", "| T3 | PUT |")),
    ("共通エラーモデル", ("required: [code, message, details]\n      properties:\n        code: { type: string, description: 機械可読", "required: [code, message]\n      properties:\n        code: { type: string, description: 機械可読"), None),
    ("ヘルスチェック", ("detail: Database available", "detail: DB OK"), None),
    ("Markdown の JSON 不正", None, ('{"expected_price": 3200}', '{"expected_price": 3200,}')),
]

def main():
    spec_text = (ROOT / "docs/openapi.yaml").read_text(encoding="utf-8")
    md_text = (ROOT / "docs/api-contract.md").read_text(encoding="utf-8")
    if "--self-test" in sys.argv:
        bad = 0
        for name, sm, mm in MUTATIONS:
            s, m = spec_text, md_text
            if sm:
                assert sm[0] in s, f"変異元が見つからない: {name}"
                s = s.replace(sm[0], sm[1], 1)
            if mm:
                assert mm[0] in m, f"変異元が見つからない: {name}"
                m = m.replace(mm[0], mm[1], 1)
            errs = []
            check(s, m, errs)
            print(f"[{'ok' if errs else 'NG'}] 不正データを検出: {name}" + (f" → {errs[0]}" if errs else ""))
            bad += not errs
        sys.exit(1 if bad else 0)
    errs = []
    check(spec_text, md_text, errs)
    for e in errs:
        print("[NG]", e)
    print("OK: 契約検証に合格" if not errs else f"NG: {len(errs)} 件の問題")
    sys.exit(1 if errs else 0)

if __name__ == "__main__":
    main()
