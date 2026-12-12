# 契約検証スクリプト

`docs/openapi.yaml` と `docs/api-contract.md` の整合性を機械的に検証します。
外部サービス（DB・Firebase・GCS・Gemini）には接続しません。

## 実行方法

検証用の依存は本番依存（`backend/requirements.txt`）から分離しています。既存の共通エラーモデルとヘルスチェックの
実装と照合するため、`backend/` の開発用依存と同じ venv に追加でインストールしてください。

```bash
# リポジトリのルートで（Worktree ごとの backend/.venv を使う）
source backend/.venv/bin/activate
pip install -r backend/requirements-dev.txt -r docs/scripts/requirements.txt

python docs/scripts/check_contract.py              # 契約の検証
python docs/scripts/check_contract.py --self-test  # 意図的な不正データで失敗することの確認
```

- 実行場所に依存しません（リポジトリのルートはスクリプトの位置から求めます）。
- 終了コード: `0` 合格 / `1` 不合格（失敗箇所と原因を `[NG]` 行で表示）。
- 契約（`docs/openapi.yaml`・`docs/api-contract.md`）を変更する PR では、両方のコマンドを実行し、結果を PR に記載してください。

## 検証内容

| # | 検証 | 内容 |
| --- | --- | --- |
| 1 | OpenAPI 3.1 の構文 | `openapi-spec-validator` |
| 2 | YAML の重複キー | 重複したキーを読み込み時にエラーにする（通常の YAML パーサーは後勝ちで黙って上書きする） |
| 3 | スキーマの誤記 | スキーマ内の未知のキーワードを検出（例: 引用符のない説明文中のカンマで生じた意図しないキー）。JSON Schema 2020-12 と OpenAPI 3.1 の正当なキーワード、`x-` 拡張は許可 |
| 4 | `$ref` の解決 | すべての参照が存在すること |
| 5 | 例とスキーマ | リクエスト・レスポンスの `example` / `examples` をスキーマで検証。`uuid`・`date-time`・`uri` の形式も検証し、日時は UTC（`Z`）であること |
| 6 | Markdown の API 一覧 | `api-contract.md` §3 の表と OpenAPI のメソッド・パスが 1 対 1 で対応すること |
| 7 | 認証マトリクス | 各操作の `x-auth`（none / optional / required / registration）と `security`、401（`WWW-Authenticate` ヘッダー付き）・403・409・503 の有無が一致し、Markdown の「認証」列とも一致すること |
| 8 | operationId | 重複がないこと |
| 9 | 業務 API の 503 | `/api` 配下の全操作に 503 があること |
| 10 | Markdown の JSON 例 | `api-contract.md` の ```` ```json ```` ブロックが正しい JSON であること。直前に `<!-- schema: 名前 -->` がある例はスキーマで検証 |
| 11 | 既存の共通エラーモデル | `backend/app/schemas/errors.py` の Pydantic モデルから生成したスキーマと、OpenAPI の `Common*` が一致すること（`title`・`description`・`default` 以外） |
| 12 | 確定／暫定の区別 | `x-contract-status: provisional` の操作と Markdown の「区分」列（暫定）が一致し、暫定は AI・ML の API だけであること |
| 13 | 既存のヘルスチェック | `/health`・`/health/db`・`/health/gemini` の例が `backend/app/routers/health.py` の実装の値と一致すること |

`--self-test` は、正常な文書に 12 種類の不正（重複キー、カンマの誤記、例の型不一致、UUID・日時の形式、未解決の `$ref`、
401 の欠落、暫定区分の誤り、Markdown との不一致、共通エラーモデルの変更、ヘルスチェックの変更、不正な JSON）を
1 つずつ加え、それぞれが検出されることを確認します。

## 既知の制約（今回は修正しない）

- **boolean schema の誤拒否**: JSON Schema 2020-12 で正当な `true` / `false` のスキーマ（例: `additionalProperties: false` 以外の位置での
  `items: false` や `properties: {name: true}`）を「スキーマがオブジェクトでない」として誤って拒否する場合がある。現在の契約では使っていない。
- **`dependentSchemas` 内部の検出漏れ**: スキーマキーワードの検査（未知のキーワード・`$ref` の解決）は `dependentSchemas` の内部をたどらない。
  現在の契約では使っていない。

これらのキーワードを契約に使う場合は、先にスクリプトを修正すること。

## 今後の対応（今回の対象外）

- 業務 API の実装後、FastAPI が生成する `app.openapi()` との照合（パス・メソッド・ステータスコード・コンポーネント名・プロパティ・必須項目）を追加する。
- CI のワークフローへの組み込みは、上記と合わせて検討する。
