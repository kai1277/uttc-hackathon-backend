# INFRA-01: Firebase Authentication・GCS・キーなし署名付き URL の設定手順書・実装計画

> 関連: [docs/architecture.md](../docs/architecture.md)（§1・§4.3・§7・§11.1・§12 R1-1 / R1-8）、
> [docs/api-contract.md](../docs/api-contract.md)（§1.2・§1.3・§2.1・I7）、
> [docs/database-schema.md](../docs/database-schema.md)（§5.6・§9）
>
> **この文書は手順の記載のみです。** 記載したクラウド設定のコマンドは、ユーザーの明示的な承認を得るまで実行しません。
> プロジェクト ID・バケット名・メールアドレスなどの環境固有の値は `<...>` のプレースホルダーで書いています。
> 実際の値は `infra/env.local.sh`（.gitignore 済み）にだけ書いてください。
>
> 改訂履歴: R0（初版）→ **R1（Codex レビューの必須指摘 M-01〜M-07 と軽微な指摘を反映）**

## 0. 凡例と実行の前提

### 0.1 コマンドの区分

| 記号 | 意味 |
| --- | --- |
| 🔍 **READ** | 読み取りのみ（状態を変更しない） |
| 🛠 **CHANGE** | クラウドのリソースを作成・変更する |
| 🔑 **IAM** | IAM の権限を変更する |
| 💴 **BILLING** | 課金が発生し得る（そのコマンドで、またはリソースを使うことで） |
| ✋ **APPROVAL** | 実行前にユーザーの承認が必要 |

🛠・🔑・💴 が付く操作は、すべて ✋ です（承認なしでは実行しません）。🔍 も本番プロジェクトへのアクセスになるため、最初の実行には承認が必要です（P-1）。

### 0.2 記載内容の確かさ

| 表記 | 意味 |
| --- | --- |
| （公式確認済み） | 2026-12-12 に公式ドキュメントで記載を確認した内容 |
| **【公式未確認】** | 公式ドキュメントで記載を確認できていない内容（取得できなかった・記載がなかった）。推測や一般的な理解に基づく |
| **【実環境未検証】** | 公式の記載はあるか推測できるが、このプロジェクトの環境・採用するバージョンで動作を確認していない内容。承認後の検証（§9）で確定させる |

公式ドキュメントの照合状況（R1 で確認したページ）:
- Firebase: Admin SDK のセットアップ、ID トークンの検証、Auth Emulator への接続、API キー、料金プラン、Authentication の制限
- Google Cloud: 署名付き URL（概要・ヘルパーでの署名）、IAM Credentials API の `signBlob` リファレンス、Cloud Storage の IAM ロール、
  バケットの再配置、論理削除（soft delete）と復元、Cloud Run のロールバック・環境変数・シークレット、Python `Blob.generate_signed_url` のリファレンス
- 取得できなかった・確認できなかったもの: Cloud Storage の料金ページ（本文を取得できず）、`roles/iam.serviceAccountTokenCreator` の権限一覧、
  IAM Credentials API の料金・具体的なクォータ値、承認済みドメインのワイルドカード可否 → 該当箇所は【公式未確認】

### 0.3 実行環境の前提（M-04）

- **すべてのコマンドは Bash で実行します**（`#!/usr/bin/env bash`、`set -euo pipefail`）。zsh など他のシェルに貼り付けて実行しないでください（`${!v}` などの Bash 固有の構文を使います）。
- リポジトリのルートで実行し、最初に必ず §0.4 の事前確認を行います。事前確認が失敗したら、その後のコマンドは実行しません。
- **プロジェクトに依存する `gcloud` コマンドには `--project="${PROJECT_ID}"` を明示します。** `gcloud config set project` で切り替える方式（既存の `setup_gcp.sh`）には頼りません。
- `IMAGE_BUCKET` などの値は `infra/env.local.sh` にだけ書き、**手順の中で `export IMAGE_BUCKET=...` のように上書きしません。**
- 出力にはプロジェクト ID・プロジェクト番号・メールアドレスが含まれます。レポート・PR・チャットに貼らないでください。

### 0.4 事前確認（🔍 READ。各手順の最初に毎回実行）

```bash
#!/usr/bin/env bash
set -euo pipefail
source infra/env.sh            # env.local.sh があれば上書きされる

# 1. 必要な変数が設定済みで、プレースホルダーが残っていないこと
for v in PROJECT_ID REGION SERVICE_NAME RUN_SA_NAME IMAGE_BUCKET; do
  val="${!v:-}"
  if [[ -z "${val}" || "${val}" == *"<"* || "${val}" == *">"* || "${val}" == your-* || "${val}" == *"your-"* ]]; then
    echo "ERROR: ${v} が未設定、またはプレースホルダーのままです。infra/env.local.sh を確認してください" >&2
    exit 1
  fi
done
SA_EMAIL="${RUN_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"

# 2. 操作するアカウントとプロジェクトを目で確認する（出力は共有しない）
echo "gcloud account : $(gcloud config get-value account 2>/dev/null)"
echo "target project : ${PROJECT_ID}"
gcloud projects describe "${PROJECT_ID}" --format='value(projectId,projectNumber,lifecycleState)'
read -r -p "上のアカウント・プロジェクトで操作してよければ yes と入力: " ans
[[ "${ans}" == "yes" ]] || { echo "中断しました" >&2; exit 1; }
```

- `gcloud projects describe` が 403・通信障害で失敗した場合も中断します（プロジェクトが存在しないとは判断しません）。
- `IMAGE_BUCKET` は現在の `infra/env.sh` にないため、§8 の変更が入るまでは `infra/env.local.sh` に `export IMAGE_BUCKET="..."` を書きます。

### 0.5 クラウド設定を変更する前の確認項目

| # | 確認内容 | 方法 | 期待結果 |
| --- | --- | --- | --- |
| C-1 | 操作アカウント・対象プロジェクト | §0.4 | 意図したアカウント・プロジェクト |
| C-2 | 必要な API の有効化状況 | §9.1 の `services list` | `iamcredentials`・`storage`・`identitytoolkit` などの状況を把握（未有効なら P-5 で有効化） |
| C-3 | 操作者の実効 IAM 権限 | `projects get-iam-policy` を自分のアカウントで絞り込み（§9.1） | Firebase の追加、IAM ロールの作成、バケットの作成、SA の IAM ポリシー変更ができること。足りなければ変更を始めない |
| C-4 | `furima-api-sa` の現在の権限 | §9.1（プロジェクト・SA リソースの IAM ポリシー） | `setup_gcp.sh` の 3 ロールのみ。想定外のロール（storage・Token Creator 等）があれば報告して止まる |
| C-5 | SA にユーザー管理のキーがないこと | §9.1 の `keys list --managed-by=user` | 0 件 |
| C-6 | 同名のバケットの有無・所属 | §4.2.1 | 所属・設定が一致する既存バケット、または「未作成と確定」（§4.2.1 の判断と承認を経たもの）。それ以外（403・認証失敗・通信障害・判定不能）は止まる |
| C-7 | Firebase の承認済みドメイン | Firebase コンソール → Authentication → 設定 | `localhost` と本番 FE のドメインだけ（Firebase 追加時に自動で入るドメインは削除しない） |
| C-8 | ブラウザ用 API キーの制限 | GCP コンソール → API とサービス → 認証情報 | HTTP リファラーと API の制限が §3.3 のとおり |
| C-9 | Cloud Run の現在の環境変数・シークレット、直前の正常なリビジョン、**変更前のトラフィック配分（リビジョンごとの割合）と最新リビジョンへの追従設定（`latestRevision: true` の有無）** | §10.2 | 記録済み（復旧に使う。リポジトリには保存しない） |
| C-10 | 変更前の IAM ポリシーの控え | §10.3 | 記録済み（リポジトリの外。共有しない） |

### 0.6 今回やらないこと
- クラウドリソースの作成・削除、IAM の変更、デプロイ、サービスアカウントキーの発行、`gcloud auth login`、GCP・Firebase への接続
- 業務 API・認証の依存関数・`integrations/storage.py`・`integrations/firebase.py` の実装（BE-02・BE-03 の担当）
- `app/config.py`・`.env.example`・ORM モデル・Alembic revision・共通スキーマの変更（DB-01 の担当）
- `infra/*.sh` の作成・変更（変更案を §8 に書くだけ）
- Firebase Auth Emulator の導入、Identity Platform へのアップグレード、Desktop OAuth クライアントの作成

---

## 1. 現在のインフラ（リポジトリからわかる範囲）

| 項目 | 現在の状態 | 出典 |
| --- | --- | --- |
| リージョン | `asia-northeast1`（Cloud Run・Cloud SQL） | `infra/env.sh` |
| Cloud Run | `furima-api`、`--allow-unauthenticated`、min 0 / max 2 インスタンス、メモリ 512Mi | `infra/deploy_backend.sh` |
| 実行サービスアカウント | `furima-api-sa@<PROJECT_ID>.iam.gserviceaccount.com`（`RUN_SA_NAME`） | `infra/env.sh`・`setup_gcp.sh` |
| SA のロール（プロジェクト単位） | `roles/cloudsql.client`、`roles/aiplatform.user`、`roles/secretmanager.secretAccessor` | `infra/setup_gcp.sh` |
| 有効な API | run・cloudbuild・artifactregistry・sqladmin・secretmanager・aiplatform | `infra/setup_gcp.sh` |
| 秘密情報 | `db-pass`（Secret Manager）→ `DB_PASS`（`--set-secrets`） | `infra/deploy_backend.sh` |
| 環境変数・シークレットの渡し方 | `gcloud run deploy --set-env-vars=... --set-secrets=...`（**どちらもデプロイのたびに、リストにないものを削除して置き換える**。公式確認済み） | `infra/deploy_backend.sh` |
| 認証・ストレージ | 未導入（Firebase・GCS・`firebase-admin`・`google-cloud-storage` のいずれもなし） | `requirements.txt`・`app/` |
| サービスアカウントキー | 使っていない（ADC。`.gitignore` でキーファイルを除外） | `.gitignore` |

- 実際のクラウドの状態（有効な API、既存のバケット、IAM ポリシー）は確認していません。承認後に §0.5・§9.1 で確認します。
- **注意**: 環境変数・シークレットを Cloud Run のコンソールや `--update-*` で追加しても、次の `deploy_backend.sh` の実行で消えます（§8.3・§10）。

---

## 2. 全体の構成

```
[ブラウザ / Vercel]
  │ ① Firebase JS SDK でログイン → ID トークン
  │ ② Authorization: Bearer <ID トークン>
  ▼
[Cloud Run: furima-api]  実行 SA = furima-api-sa（キーなし。ADC = メタデータサーバー）
  ├─ Firebase Admin SDK: verify_id_token（check_revoked=False。projectId を明示）
  ├─ GCS（非公開バケット）: create / get / delete ← バケットだけに付与したカスタムロール
  └─ IAM Credentials API: signBlob（furima-api-sa が自分自身の鍵で署名）← SA リソースだけに付与した signBlob 単独のカスタムロール
        └→ V4 署名付き URL（GET、900 秒）をレスポンスに含める
[ブラウザ] ──署名付き URL──▶ GCS（公開可能な商品の画像だけ）
```

方針:
- **サービスアカウントキーを発行・保存しない。** Cloud Run ではメタデータサーバーの認証情報を使う。ローカルの扱いは §3.6・§5.4。
- **新しいサービスアカウントは作らない**（本番）。既存の `furima-api-sa` に、バケット単位・SA リソース単位に絞った権限を追加する。
- **バケットは公開しない。** `allUsers` / `allAuthenticatedUsers` には一切付与しない。公開アクセス防止で強制的に防ぐ。

---

## 3. Firebase Authentication

### 3.1 Firebase プロジェクトと既存の GCP プロジェクトの関係

**既存の GCP プロジェクトに Firebase を追加します**（新しいプロジェクトは作りません）。

- Firebase のプロジェクト ID は GCP のプロジェクト ID と同じになります。ID トークンの `aud`・`iss` 検証に使う `FIREBASE_PROJECT_ID` は、`PROJECT_ID` と同じ値です。
- ID トークンの検証にはプロジェクト ID が必要で、Admin SDK は ①初期化時の `projectId` オプション → ②サービスアカウント JSON の `project_id` → ③環境変数 `GOOGLE_CLOUD_PROJECT` の順で決めます（公式確認済み）。
  **BE-02 は環境変数による暗黙の決定に頼らず、`projectId` を初期化時に必ず明示します**（`FIREBASE_PROJECT_ID`、なければ `GOOGLE_CLOUD_PROJECT` の値を渡す。§3.4）。
- 手順: Firebase コンソールで新しいプロジェクトの作成を始め、**「Google Cloud プロジェクトに Firebase を追加」** から既存のプロジェクトを選び、規約に同意して「Firebase を追加」。
  このとき Firebase が Admin SDK 用のサービスアカウント（`firebase-adminsdk-...`）を自動で作ることがあります。**このサービスアカウントのキーは発行しません**（今回の構成では使いません）。
- 課金（§3.7 にまとめて記載）: 請求先アカウントをリンクしたプロジェクトは Blaze プランに自動で切り替わります（公式確認済み）。
  既存プロジェクトには Cloud SQL・Cloud Run のため請求先アカウントがリンク済みなので、Firebase を追加すると Blaze として扱われる見込みです（「追加時」の挙動そのものの記載は【公式未確認】）。

### 3.2 認証プロバイダー

ARCH-01 の設計書はプロバイダーを指定していません（DB にメールアドレス・パスワードを保存しないこと、`uid` だけを使うことだけが決まっています）。
**推奨案: Google ログインのみ。** ただし **FE-02 との整合確認と全体管理側の決定（U-1）までは確定扱いしません。** 決定前に P-3 を実行しないでください。

| 案 | 長所 | 短所 |
| --- | --- | --- |
| **Google（推奨案）** | パスワードを扱わない。設定が最小。デモで使いやすい | Google アカウントが必要 |
| メール／パスワード | アカウントなしで試せる | パスワードリセット・メール確認の画面が FE に必要。総当たり対策の検討が必要 |

Firebase コンソールでの設定（✋ APPROVAL / 🛠 CHANGE。U-1 の確定後）:
1. Authentication → 「始める」→ Sign-in method → **Google** を有効化（サポートメールを選択）。
2. Authentication → 設定 → **承認済みドメイン**: `localhost` と本番 FE のドメイン（`uttc-hackathon-jet.vercel.app`）を登録する。それ以外のドメインは追加しない。
   - Vercel のプレビュー環境（デプロイごとに変わる `*.vercel.app`）はワイルドカードで登録できない前提とし、プレビュー環境ではログインできないものとして扱う【公式未確認】。
     必要になったら、そのドメインを個別に追加する（✋）。
3. 匿名ログイン・その他のプロバイダーは有効にしない。
4. **Identity Platform へのアップグレードは今回の対象外**です（課金体系・機能が変わるため。コンソールでアップグレードを促されても行わない）。

### 3.3 フロントエンド（FE-02）の Firebase 設定

Firebase コンソール → プロジェクトの設定 → マイアプリ → **ウェブアプリを追加**（✋ / 🛠）すると、`firebaseConfig` が表示されます。

| Vercel / `.env.local` の環境変数（案。名前は FE が決める） | `firebaseConfig` の項目 | 秘密か |
| --- | --- | --- |
| `VITE_FIREBASE_API_KEY` | `apiKey` | **秘密ではない**（ブラウザに配布される） |
| `VITE_FIREBASE_AUTH_DOMAIN` | `authDomain` | 秘密ではない |
| `VITE_FIREBASE_PROJECT_ID` | `projectId` | 秘密ではないが環境固有値。リポジトリにはコミットしない |
| `VITE_FIREBASE_APP_ID` | `appId` | 秘密ではない |

- Firebase 関連の API は API キーを認可には使いません（公式確認済み）。ただし悪用を減らすため、GCP コンソールの「API とサービス → 認証情報」で
  そのブラウザキーに次の制限をかけます（✋ / 🛠）:
  - **HTTP リファラーの制限**: `http://localhost:5173/*` と本番 FE のドメイン
  - **API の制限**: Authentication に必要な **Identity Toolkit API（`identitytoolkit.googleapis.com`）** と **Token Service API（`securetoken.googleapis.com`）**（公式確認済み）。
    Firebase Management API（`firebase.googleapis.com`）は、FE で Analytics など他の Firebase 機能を使う場合にだけ追加する（公式の許可リストには全プロダクト向けとして記載あり）。
    今後 Firebase の機能を追加したら、その API を制限リストに追加する必要がある（公式確認済み）。
- フロントエンドのリポジトリは公開なので、値は Vercel の環境変数と `.env.local`（git 管理外）に置きます。
- FE は `getIdToken()` で取得したトークンを `Authorization: Bearer` で送り、401 のときは `getIdToken(true)` で 1 回だけ再試行する（api-contract.md §1.3）。

### 3.4 バックエンド（BE-02）の ID トークン検証

```python
# app/integrations/firebase.py（BE-02 の実装イメージ。ここでは実装しない）
import os
import threading

import firebase_admin
from firebase_admin import auth

_APP_NAME = "furima"
_lock = threading.Lock()                       # 同時の初回リクエストで二重に初期化しない
_app: firebase_admin.App | None = None

def _get_app() -> firebase_admin.App:
    global _app
    if _app is not None:
        return _app
    with _lock:
        if _app is None:
            project_id = settings.firebase_project_id or settings.google_cloud_project
            if not project_id:
                raise AuthUnavailable()        # 503 auth_unavailable（未設定でもアプリは起動する）
            # credential を渡さない → ADC。projectId は必ず明示する（環境変数による暗黙の決定に頼らない）
            _app = firebase_admin.initialize_app(options={"projectId": project_id}, name=_APP_NAME)
    return _app

def verify(token: str) -> str:
    if os.environ.get("FIREBASE_AUTH_EMULATOR_HOST"):
        raise AuthUnavailable()                # Emulator は採用しない。設定されていたら常に認証を拒否（§3.6.2）
    decoded = auth.verify_id_token(token, app=_get_app(), check_revoked=False)
    return decoded["uid"]
```

- `initialize_app` は同じ名前のアプリを 2 回作ると例外になるため、ロック（または `get_app` で既存を確認）で初回の同時実行に備えます。
- `check_revoked=False`（失効確認なし。api-contract.md §1.3 の制約）。Admin SDK の ID トークン検証自体は失効を確認しません（公式確認済み）。
- 公式ドキュメントは「ID トークンの検証にはサービスアカウントが必要」「プロジェクト ID が必要」と記載しています（公式確認済み）。
  Cloud Run では実行 SA（ADC）がこれを満たします。`furima-api-sa` への追加の IAM ロールは不要の見込みです【実環境未検証】（§9.3 で確認）。
- 例外の分類（**401: トークンが不正・期限切れ等の利用者側の問題 / 503: 公開鍵の取得失敗・プロジェクト ID 未設定・Emulator 設定の検出などの基盤側の問題**）とログは
  api-contract.md §1.3 の表のとおり。トークンをログに出さない。
- `firebase-admin` は `google-cloud-storage` に推移的に依存するため、BE-03 が固定するバージョンと衝突しないことを `pip check` で確認する（architecture.md §6）。

### 3.5 Cloud Run 上の認証方式

| レイヤー | 方式 |
| --- | --- |
| Cloud Run の呼び出し | **`--allow-unauthenticated` のまま**（ブラウザから直接呼ぶため、Cloud Run の IAM 認証は使わない） |
| アプリのユーザー認証 | Firebase の ID トークンを FastAPI で検証（認証マトリクス） |
| アプリから GCP への認証 | 実行 SA `furima-api-sa` の ADC（メタデータサーバー）。キーファイルなし |
| Emulator | **`FIREBASE_AUTH_EMULATOR_HOST` を Cloud Run に設定しない**（§3.6.2） |

### 3.6 ローカル開発・テスト時の認証方式（M-01）

#### 3.6.1 用途ごとの方式

| 用途 | 方式 | 実際の Firebase・GCP に接続するか |
| --- | --- | --- |
| **自動テスト（pytest・CI）** | Firebase を呼ばない。`app.dependency_overrides[get_current_user]` や `integrations/firebase.py` のフェイク・モックで差し替える（architecture.md §4.1） | **接続しない** |
| ローカルで実際の ID トークンを検証（任意の手動確認） | FE（`localhost`）でログインして得たトークンを、ローカルの BE が `check_revoked=False` で検証。`projectId` は `backend/.env` の `FIREBASE_PROJECT_ID` で明示 | Google の公開鍵の取得のみ |
| ローカルで管理系 API を使う（今回は不要） | ユーザー管理・失効確認（`check_revoked=True`）など Firebase Authentication の管理 API を呼ぶ場合 | 接続する |

**ローカルでの ADC について（公式の記載の整理）**:
- Firebase Authentication は、**gcloud の標準の OAuth クライアント ID で作成したエンドユーザーの認証情報（`gcloud auth application-default login` の既定）を受け付けない**と公式に記載されています（公式確認済み）。
  この制約は Firebase Authentication の**管理 API の呼び出し**に影響します。
- 一方、`check_revoked=False` の通常の ID トークン検証は、Google の公開鍵を取得してローカルで署名・`aud`・`iss`・期限を確認する処理です。
  **標準のユーザー ADC で通常の検証が必ず失敗するとは言えません。** ただし、採用する `firebase-admin` のバージョンが初期化時・検証時に認証情報をどう扱うかに依存するため、
  **BE-02 が `requirements.txt` で固定するバージョンで、標準のユーザー ADC で通常の検証ができるかを手動で確認します**【実環境未検証】。
- 標準のユーザー ADC で目的の操作ができない場合（管理 API が必要になった場合を含む）は、**独自の OAuth クライアント ID（アプリケーションの種類: デスクトップ アプリ）**を使って ADC を作ります（公式確認済み）:
  ```bash
  # ✋ APPROVAL（OAuth クライアントの作成が必要。今回の必須作業ではない）
  gcloud auth application-default login --client-id-file="<リポジトリ外のパス>/client_secret_<...>.json"
  ```
  - エンドユーザーの認証情報で初期化する場合、Firebase Authentication は**初期化時のプロジェクト ID の指定が必須**です（公式確認済み）。§3.4 のとおり常に `projectId` を明示します。
  - **OAuth クライアントの設定ファイル（`client_secret_*.json`）は Git 管理外に置きます。** リポジトリの外（例: `~/.config/<任意>/`）に保存し、リポジトリ内に置かないでください。
    現在の `.gitignore` は `client_secret*.json` を除外していないため、`.gitignore` への追加を別タスクで提案します（今回は変更しない）。
  - **Desktop OAuth クライアントの作成は今回の必須作業としません**（必要になった時点で P-15 として承認を取る）。

#### 3.6.2 Firebase Auth Emulator の誤設定防止（M-07）

- **Emulator は導入しません。**
- `FIREBASE_AUTH_EMULATOR_HOST` が設定されていると、Admin SDK は Emulator が発行した**署名のない ID トークンを受け付けます**。公式も「本番では設定しないこと」と警告しています（公式確認済み）。
- 対策:
  1. **Cloud Run に `FIREBASE_AUTH_EMULATOR_HOST` を設定しない。** `deploy_backend.sh` の環境変数リストに含めず、§8.3 のデプロイ前チェックで、サービスに設定されていたら中断する。
  2. **BE-02 は、`FIREBASE_AUTH_EMULATOR_HOST` が設定されていたら認証を拒否する**（503 `auth_unavailable`。トークンの検証を行わない）。
     Emulator を採用しないため、本番に限らず**どの環境でも**拒否するのが最も単純で安全です（ローカルで誤って設定した場合も検出できる）。ログには安全な分類（例: `emulator_env_detected`）だけを出し、値は出さない。
  3. **BE-02 で回帰テストを追加する**: `monkeypatch.setenv("FIREBASE_AUTH_EMULATOR_HOST", "127.0.0.1:9099")` の状態で認証が必要な API を呼び、
     503 `auth_unavailable` になること、`verify_id_token` が呼ばれないこと、ログに値が出ないことを確認する。

### 3.7 費用（Firebase・GCS・IAM Credentials）

| 項目 | 内容 | 確かさ |
| --- | --- | --- |
| Firebase の料金プラン | 請求先アカウントをリンクしたプロジェクトは Blaze（従量課金）に自動で切り替わる。既存プロジェクトはリンク済みのため Blaze として扱われる見込み | リンク時の自動切り替えは公式確認済み。追加時の挙動そのものは【公式未確認】 |
| Firebase Authentication | Google ログインなど大部分の機能は無料のプロダクトとして扱われている。電話番号認証は有料。Identity Platform にはアップグレードしない | 公式確認済み（料金プランのページ）。Identity Platform を使わない場合の日次上限の扱いは【公式未確認】 |
| GCS の保存料金 | Standard クラス、`asia-northeast1`。データ量は小さい見込み | 単価は【公式未確認】（料金ページを取得できず） |
| GCS の論理削除 | 論理削除されたオブジェクトは保持期間（既定 7 日）が終わるまで保存料金がかかる | 公式確認済み |
| GCS の転送料金 | 署名付き URL でブラウザが直接画像を取得するため、インターネットへの下り転送（egress）が課金対象になり得る。画像サイズ・閲覧数に比例 | 課金対象であることの一般的な理解のみ。単価・無料枠は【公式未確認】 |
| GCS の操作料金 | アップロード・取得・削除の操作回数に応じて課金 | 【公式未確認】 |
| IAM Credentials API（signBlob） | 料金・具体的なクォータ値 | **【公式未確認】**（今回確認できず。§6 の計測で呼び出し回数を記録する） |
| Cloud Run | 計測・再デプロイ時のわずかな実行料金 | 既存の料金体系どおり |

### 3.8 Firebase に必要な IAM 権限

| 主体 | 権限 | 理由 |
| --- | --- | --- |
| `furima-api-sa` | **追加なし**（見込み）【実環境未検証】 | `verify_id_token`（`check_revoked=False`）は公開鍵の取得とローカルでの検証。失効確認・ユーザー管理は行わない |
| 設定する人（ユーザー） | プロジェクトのオーナー／編集者相当 | Firebase の追加・プロバイダー設定・ウェブアプリの登録・API キーの制限（C-3 で事前確認） |

---

## 4. Google Cloud Storage

### 4.1 バケットの設計

| 項目 | 値 | 理由 |
| --- | --- | --- |
| 名前 | `<PROJECT_ID>-furima-images`（案） | バケット名は全世界で一意。プロジェクト ID を含むため環境固有値として扱い、`infra/env.local.sh` に書く |
| ロケーション | `asia-northeast1`（単一リージョン） | Cloud Run と同じ。後から別のロケーションに移すには「バケットの再配置」（Storage Intelligence の構成が前提、最低でも数日かかる場合がある）が必要（公式確認済み）。**実質的に作成時に正しく決める**前提で扱う |
| ストレージクラス | Standard | 頻繁に読む |
| 均一なバケットレベルのアクセス | **有効** | ACL を無効にし、IAM だけで制御する（有効化して 90 日経つと無効にできない） |
| 公開アクセス防止 | **enforced** | `allUsers` / `allAuthenticatedUsers` による読み取りを失敗させ、付与もできなくなる。署名付き URL には影響しない |
| 論理削除（soft delete） | 既定の 7 日のまま | 誤削除から 7 日間は復元できる（公式確認済み。§10）。その間も保存料金がかかる（§3.7） |
| バージョニング | 無効 | 上書きしない（`if_generation_match=0`）ので不要 |
| CORS | 設定しない | `<img src>` での表示は CORS 不要。FE が `fetch` で画像を読む必要が出たら再検討 |
| ライフサイクル（自動削除） | **設定しない** | 紐付け済みの画像も同じ `images/` 配下にあり、経過日数での自動削除は商品画像を消してしまう。回収は DB を確認するスクリプトで行う（§4.5） |
| オブジェクト名 | `images/{uuid4}.{jpg\|png\|webp}`（BE-03 が生成） | api-contract.md I7 |

### 4.2 作成手順（記載のみ）

#### 4.2.1 既存バケットの確認（🔍 READ。403・通信障害を「未作成」と判断しない）

```bash
# §0.4 の事前確認を実行済みであること（IMAGE_BUCKET は env.local.sh の値。ここで上書きしない）
set +e
out="$(gcloud storage buckets describe "gs://${IMAGE_BUCKET}" --project="${PROJECT_ID}" --format=json 2>&1)"
rc=$?
set -e
if [[ ${rc} -eq 0 ]]; then
  echo "既存のバケットがあります → §4.2.2 で所属と設定を確認する（作成しない）"
else
  # エラー出力の文字列による自動判定は行わない（形式が未検証のため）。非ゼロ終了はすべてここで停止する
  echo "取得に失敗しました。作成せずに停止します（下記の手順で人が判断する）" >&2
  exit 1
fi
```

取得に失敗した場合の扱い（自動判定はしない。作成コマンドはこの確認の後に続けて実行しない）:

| 状況 | 扱い |
| --- | --- |
| 取得成功（`rc=0`） | 既存バケット。§4.2.2 で所属・設定を確認する（作成しない） |
| 対象バケットが未作成と**確定**できた | 作業者がエラー内容（共有しない）を読み、対象のバケット名そのものが存在しないことを明確に示していると判断できた場合に限り、その判断をユーザーに報告し、**別途承認を得てから** §4.2.3 の作成に進む |
| 403・認証失敗・通信障害・タイムアウト | 停止。名前・権限・認証・ネットワークを見直す |
| 上記のどれか判断できない | 停止して報告（「未作成」とみなさない） |

- 403 は「別のプロジェクトに同名のバケットがある」「自分に権限がない」のどちらの可能性もあるため、**作成を試さず停止**し、名前・権限を見直します。
- `not found` や `404` を含むかどうかといった文字列での判定は行いません。gcloud のエラー形式は【実環境未検証】（V-6）であり、汎用的な not found（プロジェクト・認証情報・コマンド自体など、バケット以外が見つからない場合）を「バケット未作成」と誤認するおそれがあるためです。
- 未作成かどうかを判断できない状態では、作成コマンドを実行しません。

#### 4.2.2 既存バケットの所属・設定の確認（🔍 READ。不一致なら何も変更せず停止）

```bash
EXPECTED_NUMBER="$(gcloud projects describe "${PROJECT_ID}" --format='value(projectNumber)')"
gcloud storage buckets describe "gs://${IMAGE_BUCKET}" --project="${PROJECT_ID}" \
  --format='yaml(name,project_number,location,location_type,default_storage_class,uniform_bucket_level_access,public_access_prevention,soft_delete_policy)'
```

| 項目 | 期待値 | 不一致のとき |
| --- | --- | --- |
| 所属プロジェクト番号 | `${EXPECTED_NUMBER}` と一致 | **停止**（他のプロジェクトのバケット。変更しない） |
| ロケーション | `ASIA-NORTHEAST1`（単一リージョン） | 停止して報告 |
| 均一なバケットレベルのアクセス | 有効 | 停止して報告（自動で直さない） |
| 公開アクセス防止 | `enforced` | 停止して報告 |
| IAM ポリシー | `allUsers` / `allAuthenticatedUsers` がない | 停止して報告 |

- 出力のフィールド名（`project_number` など）は gcloud のバージョンで異なる可能性があります【実環境未検証】。読み取れなかった項目は「不一致」として扱います。
- 既存バケットの設定を変更する場合は、改めて報告し承認を取ります（このバケットを他の用途で使っている可能性があるため）。

#### 4.2.3 作成と確認

前提: §4.2.1 で「未作成と確定」し、その判断について承認を得ていること（既存バケットがある場合・判断できない場合は実行しない）。

```bash
# 🛠 CHANGE / 💴 BILLING（保存量・操作回数・転送量に応じて課金）/ ✋ APPROVAL（P-6）
gcloud storage buckets create "gs://${IMAGE_BUCKET}" \
  --project="${PROJECT_ID}" \
  --location="${REGION}" \
  --default-storage-class=STANDARD \
  --uniform-bucket-level-access \
  --public-access-prevention

# 🔍 READ: §4.2.2 と同じ確認（所属・ロケーション・均一なアクセス・公開アクセス防止）
# 🔍 READ: バケットの IAM に allUsers / allAuthenticatedUsers がないこと
gcloud storage buckets get-iam-policy "gs://${IMAGE_BUCKET}" --project="${PROJECT_ID}" --format=json
```

- 公開アクセス防止が効くまで最大 10 分かかることがあります。
- 組織のポリシーで公開アクセス防止を強制する方法もありますが、組織の管理権限が必要で影響範囲が大きいため、今回はバケット単位で設定します。

### 4.3 アップロード・取得・削除・配信の流れ（BE-03）

| 操作 | API | 必要な権限 | 備考 |
| --- | --- | --- | --- |
| アップロード | `blob.upload_from_string(data, content_type=..., if_generation_match=0)` | `storage.objects.create` | **上書き禁止**。上書きには `storage.objects.delete` も必要になる（公式確認済み）。`if_generation_match=0` で同名のオブジェクトがあれば失敗させる |
| 削除 | `blob.delete()` | `storage.objects.delete` | 補償削除・差し替えで外れた画像 |
| 署名付き URL（GET） | `blob.generate_signed_url(version="v4", method="GET", ...)` | 署名者の `storage.objects.get` ＋ 署名者 SA に対する `iam.serviceAccounts.signBlob` | URL によるアクセスは**署名した SA の権限**で判定される（署名者がオブジェクトを読める必要がある。公式確認済み） |
| オブジェクトの一覧 | — | **付与しない** | 孤立オブジェクトの回収は管理者の認証情報で実行（architecture.md §11.1） |

- **BE-03 への注意**: バケットのメタデータを読む `client.get_bucket(name)` は `storage.buckets.get` が必要になるので使わず、
  API を呼ばない `client.bucket(name)` を使う。
- 未紐付け画像（`image_uploads`）の URL は発行しない（api-contract.md §2.1・I7）。バケットは非公開なので、URL がなければ誰も読めない。
  これはアプリの責務で、インフラ側は「バケットを公開しない」ことで担保する。

### 4.4 バケット単位の最小権限

**推奨: 3 つの権限だけを持つカスタムロールを作り、画像バケットだけに付与する。**

| 案 | 含まれる `storage.objects.*` | 評価 |
| --- | --- | --- |
| **カスタムロール `furimaImageObjectRW`（推奨）** | `create`・`get`・`delete` のみ | 必要最小限。一覧（`list`）・メタデータ更新（`update`）・ACL などを含まない |
| `roles/storage.objectUser` | `create`・`delete`・`get`・`list`・`move`・`restore`・`update` など（公式確認済み） | 一覧・更新・移動・復元が余分。カスタムロールを作れない場合の代替 |
| `roles/storage.objectAdmin` | オブジェクトの全権限 | 過大。採用しない |
| `roles/storage.objectCreator` ＋ `roles/storage.objectViewer` | `objectCreator` は削除・上書きを含まない（公式確認済み）。`objectViewer` は `get`・`list` | 削除できないので要件を満たさない |

**カスタムロールの存在確認と作成の分岐**（`furimaImageObjectRW`・`furimaSignBlobOnly`（§5.2.4）共通。確認と作成を無条件に続けて実行しない）:

| 確認結果 | 扱い |
| --- | --- |
| 存在し、`includedPermissions` が期待する権限と**完全一致**（過不足なし）し、削除済み（`deleted: true`）でない | 作成をスキップし、付与の手順へ進む |
| 存在するが権限が一致しない（過不足がある）、または削除済み | **何も変更せず停止**して報告（ロールの更新・削除・取り消しは別途判断） |
| 未作成と**確定**できた | 作業者がエラー内容（共有しない）を読み、対象のロールそのものが存在しないと判断できた場合に限り、その判断を報告し、**承認を得てから**作成する |
| 403・認証失敗・通信障害・判定不能 | 停止（「未作成」とみなさない） |

```bash
# 🔍 READ: set -euo pipefail 環境でも確認コマンドの非ゼロ終了で中断せず、結果を分岐させる
ROLE_ID="furimaImageObjectRW"
EXPECTED_PERMS="$(printf '%s\n' storage.objects.create storage.objects.delete storage.objects.get | LC_ALL=C sort)"
set +e
out="$(gcloud iam roles describe "${ROLE_ID}" --project="${PROJECT_ID}" \
  --format='value(deleted)' 2>&1)"
rc=$?
set -e
if [[ ${rc} -ne 0 ]]; then
  # 文字列による自動判定はしない。上の表に従い人が判断する（作成はこの後に続けて実行しない）
  echo "${ROLE_ID}: 取得に失敗しました。停止します（未作成と確定できる場合のみ、承認後に作成）" >&2
  exit 1
fi
if [[ -n "${out}" && "${out}" != "False" && "${out}" != "false" ]]; then
  echo "${ROLE_ID}: 削除済みのロールです。停止して報告します" >&2
  exit 1
fi
actual="$(gcloud iam roles describe "${ROLE_ID}" --project="${PROJECT_ID}" \
  --flatten=includedPermissions --format='value(includedPermissions)' | LC_ALL=C sort)"
if [[ "${actual}" == "${EXPECTED_PERMS}" ]]; then
  echo "${ROLE_ID}: 存在し、権限が完全一致 → 作成をスキップ"
else
  echo "${ROLE_ID}: 存在するが権限が一致しません。何も変更せず停止して報告します" >&2
  exit 1
fi
```

- `--format`・`--flatten` での出力形式（`deleted` が未設定のとき空になるか等）は【実環境未検証】（V-6）です。期待どおりに読み取れない場合は「不一致」として停止します。
- 上の確認で「存在し完全一致」となった場合、次の `roles create` は実行しません。

```bash
# 🔑 IAM / 🛠 CHANGE / ✋ APPROVAL（P-7）: 上の確認で「未作成と確定」し承認を得た場合のみ。カスタムロールを定義（定義するだけで誰にも付与しない）
gcloud iam roles create furimaImageObjectRW --project="${PROJECT_ID}" \
  --title="Furima image object read/write" \
  --description="Create/get/delete objects in the image bucket only" \
  --permissions=storage.objects.create,storage.objects.get,storage.objects.delete \
  --stage=GA
# 作成した場合は、上の 🔍 READ を再実行して「存在し、権限が完全一致」となることを確認してから付与に進む

# 🔑 IAM / ✋ APPROVAL（P-8）: 画像バケットだけに付与（プロジェクト全体には付与しない）
gcloud storage buckets add-iam-policy-binding "gs://${IMAGE_BUCKET}" \
  --project="${PROJECT_ID}" \
  --member="serviceAccount:${SA_EMAIL}" \
  --role="projects/${PROJECT_ID}/roles/furimaImageObjectRW"
```

- 定義は「プロジェクトのカスタムロール」ですが、付与先は**バケットの IAM ポリシー**なので、他のバケットには効きません。
- `furima-api-sa` にはプロジェクト単位のストレージ権限を付与しません。

### 4.5 孤立画像・期限切れ画像の回収

| 対象 | 方法（database-schema.md §9.4・§9.6） | 実行者・権限 |
| --- | --- | --- |
| 期限切れの未紐付け画像 | `image_uploads` の DELETE（`expires_at < now() - 1h`）→ commit 成功後に GCS を削除 | 管理者が `backend/scripts/cleanup_images.py`（BE-03）を手動実行 |
| 孤立オブジェクト | `images/` を一覧（作成から 2 時間以上）→ 両テーブルを 1 文で確認 → どちらにもないものだけ削除 | 同上 |

- 実行は**管理者のユーザー認証情報**で行います。一覧の権限（`storage.objects.list`）は管理者だけが持ち、Cloud Run の SA には付与しません。
- 既定は確認モード（削除しない）、`--execute` のときだけ削除します。本番の DB・GCS に対する実行は、別途承認された手順でのみ行います。
- 本番の DB に接続するため、Cloud SQL Auth Proxy などの手順が別に必要です（今回の範囲外。CLAUDE.md §4 の規則に従い、承認なしで行わない）。
- GCS のライフサイクルルールは使いません（§4.1）。定期実行（Cloud Scheduler 等）も今回は行いません。
- 誤って削除した画像は論理削除によって 7 日間は復元できます（§10.1 の手順）。

---

## 5. キーなし署名付き URL

### 5.1 仕組み

V4 署名付き URL は、URL の内容（メソッド・オブジェクト・有効期限など）をサービスアカウントの秘密鍵で署名したものです。
キーファイルがない環境では、**IAM Credentials API の `signBlob`** に署名を依頼します。秘密鍵は Google が管理し、外に出ません。

```
furima-api-sa（Cloud Run の ADC: アクセストークン）
   └─ POST iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/<furima-api-sa>:signBlob
        └─ 署名 → V4 署名付き URL（署名者 = furima-api-sa）
ブラウザ → GCS: GCS は署名を検証し、furima-api-sa の権限（storage.objects.get）でアクセスを許可
```

- `signBlob` の呼び出しには、**署名に使う SA リソースに対する `iam.serviceAccounts.signBlob` 権限**が必要です（公式確認済み）。
- Service Account Credentials API（`iamcredentials.googleapis.com`）が有効である必要があります（公式確認済み）。
- V4 署名付き URL の有効期限の上限は 604,800 秒（7 日）です（公式確認済み）。本番は **900 秒**を使います。

### 5.2 署名用の IAM 権限（M-02）

#### 5.2.1 推奨構成

| 項目 | 内容 |
| --- | --- |
| API | IAM Service Account Credentials API（`iamcredentials.googleapis.com`）の有効化が必要（公式確認済み）。Cloud Storage API（`storage.googleapis.com`） |
| 署名に使う SA | **`furima-api-sa`（既存の実行 SA）**。署名専用の SA は作らない |
| 付与するロール | **カスタムロール `furimaSignBlobOnly`（権限は `iam.serviceAccounts.signBlob` の 1 つだけ）**（推奨） |
| 付与先（誰に） | `furima-api-sa` |
| 付与対象（どのリソースに） | **`furima-api-sa` 自身（SA リソースの IAM ポリシー）だけ**。プロジェクト・他の SA には付与しない |
| GCS の権限 | 署名者 `furima-api-sa` がバケットに対して `storage.objects.get` を持つ（§4.4 のカスタムロールに含まれる） |
| 簡易代替案 | `roles/iam.serviceAccountTokenCreator` を、同じく `furima-api-sa` 自身だけに付与（§5.2.3） |

#### 5.2.2 自身への付与で何が増えるか（重要）

- **自分自身への付与でも、新しい能力が追加されます。** Cloud Run の SA は、メタデータサーバーから自分のアクセストークンを取得できますが、
  **自分の Google 管理の鍵で任意のデータに署名する能力（signBlob）は元々持っていません。** 付与によって、`furima-api-sa` の ID として署名する能力が新しく加わります。
- **`signBlob` は GCS 専用の権限ではありません。** 渡された**任意のバイト列**に SA の鍵で署名できるため、次のような用途にも使えます。
  - `furima-api-sa` がアクセスできる**任意のオブジェクト・任意のメソッド**（GET だけでなく、権限がある範囲の PUT・DELETE など）の署名付き URL を作る
  - SA の鍵による署名を信頼する他のシステム向けの署名を作る
- そのため、署名能力の影響範囲は「`furima-api-sa` がアプリのコードから実行されたときにできること」に限定されることが前提です。
  影響を抑えるために、①GCS の権限を画像バケットの `create`・`get`・`delete` だけに絞る（§4.4）、②付与対象を SA 自身だけにする、③署名処理を `integrations/storage.py` に閉じ込め、GET の URL しか作らない、を組み合わせます。
- 「元々持っている権限は増えない」という R0 の記述は誤りでした（R1 で訂正）。

#### 5.2.3 ロールの比較

| 案 | 含まれる権限 | 評価 |
| --- | --- | --- |
| **カスタムロール `furimaSignBlobOnly`（推奨）** | `iam.serviceAccounts.signBlob` のみ | 必要最小限。ただし上記のとおり任意データへの署名ができる |
| `roles/iam.serviceAccountTokenCreator`（簡易代替案） | `signBlob` に加え、アクセストークン・ID トークンの発行、JWT の署名などを含む（公式の署名付き URL のページが署名用に案内しているロール）。権限の完全な一覧は【公式未確認】 | 作成の手間がない代わりに余分な権限を含む。カスタムロールを作れない場合に限り使う |

- カスタムロールに `iam.serviceAccounts.signBlob` を含められること（カスタムロールでのサポート状況）は、公式資料で `SUPPORTED` と確認済みです（N-3）。ただし作成前に次の 🔍 コマンドで対象プロジェクトでの `customRolesSupportLevel` を確認する手順は維持します。
  `SUPPORTED` 以外が返った場合は、報告したうえで簡易代替案（Token Creator）を使うかを判断します。

#### 5.2.4 コマンド（記載のみ）

```bash
# 🔍 READ（403・通信障害で失敗した場合は「未作成」「未付与」と判断せず停止）
gcloud services list --enabled --project="${PROJECT_ID}" --filter='config.name=iamcredentials.googleapis.com'
gcloud iam service-accounts get-iam-policy "${SA_EMAIL}" --project="${PROJECT_ID}" --format=json
# furimaSignBlobOnly の存在確認は §4.4 の「カスタムロールの存在確認と作成の分岐」と同じ手順で行う
#   ROLE_ID="furimaSignBlobOnly"、EXPECTED_PERMS="iam.serviceAccounts.signBlob"（1 つだけ）
#   存在し完全一致 → P-9a をスキップ / 不一致・削除済み → 停止・報告 / 未作成と確定 → 承認後に P-9a / 403・通信障害・判定不能 → 停止
# カスタムロールで signBlob を使えるか（customRolesSupportLevel が SUPPORTED であることを確認。公式資料では SUPPORTED）
gcloud iam list-testable-permissions \
  "//iam.googleapis.com/projects/${PROJECT_ID}/serviceAccounts/${SA_EMAIL}" \
  --filter='name=iam.serviceAccounts.signBlob' --format='table(name,customRolesSupportLevel)'

# 🛠 CHANGE / ✋ APPROVAL（P-5）: API の有効化（IAM Credentials API の料金は【公式未確認】）
gcloud services enable iamcredentials.googleapis.com --project="${PROJECT_ID}"

# 🔑 IAM / 🛠 CHANGE / ✋ APPROVAL（P-9a）: 上の確認で「未作成と確定」し承認を得た場合のみ。signBlob 単独のカスタムロールを定義（定義するだけで誰にも付与しない）
gcloud iam roles create furimaSignBlobOnly --project="${PROJECT_ID}" \
  --title="Furima signBlob only" \
  --description="iam.serviceAccounts.signBlob only. Grant on the run SA resource itself" \
  --permissions=iam.serviceAccounts.signBlob \
  --stage=GA
# 作成した場合は、存在確認を再実行して「存在し、権限が完全一致」となることを確認してから付与に進む

# 🔑 IAM / ✋ APPROVAL（P-9b）: furima-api-sa 自身の SA リソースにだけ付与
gcloud iam service-accounts add-iam-policy-binding "${SA_EMAIL}" \
  --project="${PROJECT_ID}" \
  --member="serviceAccount:${SA_EMAIL}" \
  --role="projects/${PROJECT_ID}/roles/furimaSignBlobOnly"

# （簡易代替案。推奨構成を使えない場合のみ・別途承認）
# gcloud iam service-accounts add-iam-policy-binding "${SA_EMAIL}" --project="${PROJECT_ID}" \
#   --member="serviceAccount:${SA_EMAIL}" --role="roles/iam.serviceAccountTokenCreator"
```

- **プロジェクト単位（`gcloud projects add-iam-policy-binding`）では付与しません。** プロジェクト単位で付与すると、プロジェクト内のすべての SA（Firebase の Admin SDK 用 SA などを含む）として署名できてしまいます。
- IAM の変更が反映されるまで時間がかかることがあります。付与直後の失敗を理由に権限を広げないでください。

### 5.3 Python SDK での実装方法（BE-03 の `integrations/storage.py`）

`google-cloud-storage` の `generate_signed_url` は、`service_account_email`（SA のメール）と `access_token`（SA のアクセストークン）を受け取ります（公式確認済み）。
認証情報が秘密鍵を持たない場合にこれらを渡すと IAM の signBlob で署名する挙動は、採用するバージョンで確認します【実環境未検証】。

```python
# 実装イメージ（BE-03 が実装する。ここでは実装しない）
import threading
from datetime import timedelta

import google.auth
from google.auth import credentials as ga_credentials
from google.auth.transport.requests import Request
from google.cloud import storage

_SCOPES = ["https://www.googleapis.com/auth/cloud-platform"]
_SIGNING_SEMAPHORE = threading.BoundedSemaphore(8)   # プロセス全体での署名の同時実行数の上限（§6.2）

class GcsImageStorage:
    def __init__(self, bucket_name: str, signing_sa: str | None, ttl_seconds: int) -> None:
        self._credentials, project = google.auth.default(scopes=_SCOPES)
        self._client = storage.Client(credentials=self._credentials, project=project)
        self._bucket = self._client.bucket(bucket_name)        # get_bucket() は使わない（§4.3）
        self._signing_sa = signing_sa
        self._ttl = timedelta(seconds=ttl_seconds)
        self._lock = threading.Lock()                          # FastAPI のスレッドプールから同時に呼ばれる

    def _signing_kwargs(self) -> dict:
        # 秘密鍵または署名機能を持つ認証情報（ローカルの SA なりすまし ADC 等）はそのまま署名できる
        if isinstance(self._credentials, ga_credentials.Signing) and not self._signing_sa:
            return {}
        with self._lock:
            if not self._credentials.valid:                    # トークンの期限切れ時だけ更新
                self._credentials.refresh(Request())
            email = self._signing_sa or getattr(self._credentials, "service_account_email", None)
            token = self._credentials.token
        if not email or email == "default":                    # Compute の認証情報は refresh 前は "default"
            raise StorageNotConfigured()                       # → 503 storage_unavailable
        return {"service_account_email": email, "access_token": token}

    def signed_url(self, storage_key: str) -> str:
        with _SIGNING_SEMAPHORE:                               # 待ち時間にも上限を設ける（BE-03 で設計）
            return self._bucket.blob(storage_key).generate_signed_url(
                version="v4", method="GET", expiration=self._ttl, **self._signing_kwargs()
            )
```

BE-03 への注意:
- **URL は秘密情報として扱う**（有効期限内は誰でも画像を取得できる）。URL・アクセストークン・署名をログに出さない。
- 例外は型名と分類だけをログに出し、503 `storage_unavailable` に変換する（architecture.md §4.3）。IAM の 403 も同じ扱い（§9.4 のモックテスト）。
- **処理時間の上限**: アクセストークンの更新・signBlob の呼び出し・（もし入れるなら）リトライを**すべて含めた**署名処理全体の時間に上限を設ける。
  signBlob の HTTP 呼び出しにタイムアウトを直接指定できるかは、採用する `google-cloud-storage`・`google-auth` のバージョンで確認する【実環境未検証】。
  指定できない場合は、全体の期限を超えたら 503 にする方法を BE-03 が設計する。自動リトライは既存方針（Gemini と同じく導入しない）に合わせ、入れる場合は回数・合計時間を制限する。
- **同時実行数の制限**: 1 リクエスト内の並列数（例: 最大 8）だけでなく、**プロセス全体**でも署名の同時実行数を制限する（複数のリクエストが同時に一覧を取ると、IAM への同時呼び出しが積み上がるため）。
- クライアントは初回利用時に 1 回だけ作り、使い回す（Gemini の `lru_cache` と同じ方式）。未設定（`GCS_BUCKET_NAME` なし）でもアプリは起動し、利用時に 503 にする。
- テストでは GCS・IAM を呼ばず、`app.dependency_overrides[get_image_storage]` でフェイクに差し替える。

### 5.4 ローカル開発時の署名方法

ローカルで本番のバケット・本番の SA を使うと、ローカルの不具合が本番データに影響します。そのため次の順で選びます。

| 方法 | 内容 | 推奨 |
| --- | --- | --- |
| A. GCS を使わない | `GCS_BUCKET_NAME` を設定せず、画像機能は 503（または BE-03 がローカル用に用意するフェイク）で開発する。テストは常にフェイク | **既定** |
| B. 開発用のバケットと SA を使う | 開発用バケット `<PROJECT_ID>-furima-images-dev` と開発用 SA `furima-dev-sa` を作り、開発用 SA には開発用バケットの権限だけを付与。開発者は `gcloud auth application-default login --impersonate-service-account=furima-dev-sa@...` でなりすます【実環境未検証】 | 実画像で FE と結合確認したい場合（作成は ✋） |
| C. 本番の SA になりすます | 開発者に本番 SA の Token Creator を付与 | **採用しない**（ローカルから本番のバケットを書き換えられるため） |

方法 B に必要な操作（すべて ✋。P-13。§0.4 の事前確認と §4.2.1 の既存確認を先に行う）:
```bash
# 🛠 CHANGE / 💴 BILLING
gcloud storage buckets create "gs://<PROJECT_ID>-furima-images-dev" --project="${PROJECT_ID}" --location="${REGION}" \
  --uniform-bucket-level-access --public-access-prevention
gcloud iam service-accounts create furima-dev-sa --project="${PROJECT_ID}" --display-name="Furima API (local dev)"
# 🔑 IAM: 開発用バケットだけに権限、開発者に開発用 SA へのなりすまし権限
gcloud storage buckets add-iam-policy-binding "gs://<PROJECT_ID>-furima-images-dev" --project="${PROJECT_ID}" \
  --member="serviceAccount:furima-dev-sa@<PROJECT_ID>.iam.gserviceaccount.com" \
  --role="projects/${PROJECT_ID}/roles/furimaImageObjectRW"
gcloud iam service-accounts add-iam-policy-binding "furima-dev-sa@<PROJECT_ID>.iam.gserviceaccount.com" --project="${PROJECT_ID}" \
  --member="user:<developer-email>" --role="roles/iam.serviceAccountTokenCreator"
```
- なりすましの場合、署名に使われるのは開発用 SA です。開発者の Token Creator は開発用 SA に対してだけ付与します。開発用 SA 自身への署名権限が別途必要かは【実環境未検証】。
- 開発用 SA のキーは発行しません。

### 5.5 `GCS_SIGNING_SERVICE_ACCOUNT` の要否（R1-8）

**結論（案）: 必須にしない。任意の上書き用として残し、Cloud Run には設定しない。**【実環境未検証: §9.3 で確定】

| 環境 | 署名に使う SA の決まり方 | 変数の要否 |
| --- | --- | --- |
| Cloud Run | ADC（Compute の認証情報）の `service_account_email`（refresh 後に実際のメールになる） | 不要 |
| ローカル・方法 B（なりすまし ADC） | なりすまし先の SA（ADC 自体が署名できる） | 不要 |
| ローカル・ユーザーの ADC のまま、特定の SA の signBlob で署名したい場合 | ユーザーの認証情報には SA のメールがない | **必要**（その場合のみ） |

- DB-01 の `gcs_signing_service_account: str | None = None` のままでよい（§7）。
- 実環境の検証で、Cloud Run 上で `service_account_email` を取得できなかった場合は、`deploy_backend.sh` で `GCS_SIGNING_SERVICE_ACCOUNT=${SA_EMAIL}` を設定する方針に切り替えます。

---

## 6. 性能・キャッシュ設計（R1-1 / M-06）

> **クラウド上での実測はしていません。** 以下は構造上の見積もりと、計測・判断の方法の提案です。**キャッシュを導入するかどうかは実測後に判断します。**

### 6.1 何が遅くなり得るか

| 要因 | 内容 |
| --- | --- |
| URL ごとの署名 | V4 の署名は URL ごとに異なる。キーがないので、**1 URL = 1 回の signBlob（HTTPS 呼び出し）** |
| IAM API への問い合わせ | 一覧 20 件なら最大 20 回、100 件なら 100 回。直列に呼ぶと、1 回あたりの往復時間 × 件数がそのまま応答時間に加わる |
| アクセストークン | トークンの更新（メタデータサーバー）は期限切れのときだけ。認証情報を使い回せば毎回は発生しない |
| コールドスタート | min-instances 0 のため、最初のリクエストは起動時間とクライアントの初期化が加わる（署名の性能とは分けて計測する） |
| IAM のクォータ | signBlob のクォータ値は【公式未確認】。計測で IAM の呼び出し回数とエラー（429 等）を記録する |

### 6.2 キャッシュを導入する場合の設計（導入は §6.4 の判断後）

前提: **本番の URL 有効期限は 900 秒**（`IMAGE_SIGNED_URL_TTL_SECONDS=900`）。FE が受け取る URL の残り有効期間は最短 10 分（600 秒。api-contract.md §2.1）。

| 項目 | 設計 |
| --- | --- |
| 範囲 | Cloud Run のインスタンスごとのメモリ（最大 2 インスタンス）。Redis 等は使わない |
| キー | `storage_key`（メソッド GET・TTL は固定。TTL を変える可能性があるならキーに TTL を含める） |
| 値 | `(url, signed_at, expires_at)`。**`signed_at` は実際に署名を始めた時刻**（署名の直前に取得した壁時計の時刻）、`expires_at = signed_at + TTL`（URL に入る有効期限と同じ基準）。署名の完了後に時刻を取ると、署名にかかった時間の分だけ満了時刻を遅く見積もってしまうため使わない |
| 最大キャッシュ時間 | **300 秒**（`now - signed_at <= 300`） |
| 再利用の条件 | **最大キャッシュ時間内、かつ `expires_at - now >= 600 + SAFETY_MARGIN`** の両方を満たす場合だけ再利用する。`SAFETY_MARGIN` はレスポンスの生成・送信・時計のずれを見込んだ余裕（例: 30 秒。BE-03 が定数で決める）。TTL=900・余裕 30 秒なら、実際の再利用期間は最大 270 秒 |
| 無効化の条件 | **TTL が 600 秒以下の場合はキャッシュを無効にする**（再利用すると残り 10 分を保証できない）。TTL - 600 - `SAFETY_MARGIN` が 0 以下の場合も実質的に再利用されない |
| FE が受け取る残り期間 | 契約の対象環境（本番、TTL=900）では、再利用の条件により FE が受け取る時点の残りが 600 秒以上になるようにする。キャッシュを使わない場合も、署名開始からレスポンス送信までの時間を差し引いて 600 秒以上残る |
| サイズ | 上限件数（例: 5,000 件）を超えたら古いものから捨てる。URL は 1 件あたり 1 KB 前後なので数 MB 程度 |
| スレッド安全 | FastAPI のスレッドプールから呼ばれるのでロックで保護 |
| 削除時 | 画像を GCS から削除したらキャッシュからも消す（同じインスタンスのみ。他のインスタンスでは古い URL が残るが、オブジェクトが消えているので 404 になるだけ） |
| **閲覧権限** | **キャッシュは「storage_key → URL」の署名結果だけを再利用する。** 商品の現在の状態と閲覧者の権限は、キャッシュの有無にかかわらず**リクエストのたびに services で確認**し、閲覧できない場合は `signed_url()` を呼ばない（キャッシュからも返さない）。キャッシュは `ImageStorage.signed_url` の内部に閉じ込め、呼び出し側からは見えないようにする |
| 同時実行の制限 | 署名処理の並列数を**リクエスト単位**（例: 最大 8）と**プロセス全体**（セマフォ。例: 最大 8）の両方で制限する（§5.3） |
| 処理時間の上限 | トークンの更新・署名・リトライを含めた全体の時間に上限を設ける（§5.3。BE-03 へ引き継ぎ） |
| 制約 | 発行済みの URL は、商品が取り消されても有効期限（最長 900 秒）までは使える（キャッシュがない場合と同じ制約。キャッシュによって延びない） |

代替・併用案:
- **並列化**: 1 レスポンス内の署名を `ThreadPoolExecutor` で並行実行する（プロセス全体の上限と併用）。キャッシュなしでも応答時間を短縮できるが、IAM への呼び出し回数は減らない。
- 一覧の件数を減らす（既定 `limit=20` のまま。FE は 100 件を一度に取らない）。
- それでも許容できない場合（R1-1）: バックエンド経由の配信など、設計の再検討を全体管理側に報告する。

### 6.3 性能測定計画（承認後に実施）

**計測の組み合わせ**:

| 軸 | 値 |
| --- | --- |
| 一覧件数（1 リクエストで署名する URL 数） | 1・20・100 |
| 署名の並列数（リクエスト内） | 1・4・8 |
| 同時リクエスト数 | 1・5・10 |
| キャッシュ | なし／あり（キャッシュの実装がある場合のみ） |

**記録する指標**:

| 指標 | 内容 |
| --- | --- |
| 応答時間 | p50・p95（参考に最大）。署名処理だけの時間と、API の応答時間全体を分けて記録 |
| IAM 呼び出し回数 | signBlob の呼び出し回数（アプリのカウンター。値・URL は出さない） |
| エラー数 | 503 の件数、IAM の 403・429 などの分類別件数（型名・ステータスのみ） |
| キャッシュヒット率 | キャッシュありの場合のみ（ヒット数 / 署名要求数） |

**手順**:
1. **署名単体の計測**（管理者用の計測スクリプト。作成は BE-03 前半 PR の後、実行は ✋）
   - 本番相当の SA で、ダミーの `storage_key`（オブジェクトが存在しなくても署名はできる）を上記の組み合わせで署名する。URL・トークンは出力しない。
   - 実行場所: **Cloud Run 上**（同じリージョン・同じ SA。ローカルからはネットワークの往復時間が異なるため参考値）。
     Cloud Run ジョブ、または計測用の一時的なリビジョン（トラフィック 0%）で実行する方法を、承認時に決める（💴 わずかな実行料金。U-7）。
2. **一覧 API の計測**（BE-03 のデプロイ後、✋）
   - 画像付きの商品を 100 件以上登録した状態で、`GET /api/items?limit=1|20|100`（契約上の上限に合わせる）を、ウォームアップ後に各組み合わせで 30 回以上計測する。
   - 初回（コールドスタート）は別に記録する。Cloud Run のリクエストログのレイテンシと、アプリのログ（署名にかかった合計時間・件数・IAM 呼び出し回数。URL は出さない）を合わせて確認する。
3. 計測で作ったテスト用の商品・画像は計測後に削除する（✋）。

### 6.4 キャッシュ導入の判断基準（案）

| 計測結果（Cloud Run、ウォーム時、同時リクエスト 1〜5） | 判断 |
| --- | --- |
| `GET /api/items?limit=20` の p95 が 500 ms 以下、かつ署名の合計が応答時間の半分未満 | キャッシュを導入しない（実装を単純に保つ） |
| p95 が 500 ms〜1 秒 | まず並列化。それでも 500 ms を超えるならキャッシュを導入 |
| p95 が 1 秒超、または IAM のエラー（429 等）が発生 | キャッシュを導入（並列化と併用） |
| キャッシュ＋並列化でも p95 が 1 秒超 | R1-1 として全体管理側に報告し、配信方式を再検討 |

- 閾値はハッカソンのデモでの体感を基準にした提案です。全体管理側の判断で変更してください。
- どの場合も、閲覧権限の確認は毎回行います。

---

## 7. 環境変数一覧

### 7.1 バックエンド（`app/config.py` の共通設定は DB-01 のまま変更なし）

| 変数 | 用途 | 必須条件 | 既定 | 設定先 | 秘密 |
| --- | --- | --- | --- | --- | --- |
| `FIREBASE_PROJECT_ID` | ID トークンの `aud`・`iss` 検証。初期化時の `projectId` として明示的に渡す | 任意（未設定なら `GOOGLE_CLOUD_PROJECT` の値を `projectId` に渡す。どちらもなければ認証が必要な API は 503） | なし | Cloud Run（`deploy_backend.sh`）、`backend/.env` | いいえ（環境固有値。コミットしない） |
| `GCS_BUCKET_NAME` | 商品画像の非公開バケット名 | 画像機能を使う環境では必須（未設定でもアプリは起動し、画像機能は 503） | なし | Cloud Run、`backend/.env`（方法 B のみ） | いいえ（環境固有値。コミットしない） |
| `GCS_SIGNING_SERVICE_ACCOUNT` | 署名に使う SA のメール（上書き用） | 任意。通常は設定しない（§5.5） | なし | 通常どこにも設定しない | いいえ（環境固有値。コミットしない） |
| `IMAGE_SIGNED_URL_TTL_SECONDS` | 署名付き URL の有効期限 | 任意 | `900`（DB-01 の範囲 60〜3600） | 本番は設定しない（900 のまま） | いいえ |
| `GOOGLE_CLOUD_PROJECT` | 既存（Gemini・Firebase の代替プロジェクト ID・GCS クライアントのプロジェクト） | 既存のまま | — | 既存 | いいえ |
| `FIREBASE_AUTH_EMULATOR_HOST` | **使わない**（設定されていたら BE-02 が認証を拒否。§3.6.2） | 設定禁止 | — | どこにも設定しない | — |

- **秘密情報は増えません。** キーファイルや `GOOGLE_APPLICATION_CREDENTIALS` は使いません（Cloud Run・ローカルとも ADC）。Secret Manager への追加もありません。
- **本番の `IMAGE_SIGNED_URL_TTL_SECONDS` は 900 秒です。** キャッシュを導入した場合、TTL が 600 秒以下ならキャッシュを無効にします（§6.2）。この関係は BE-03 がコード上の定数・判定で固定します。
- キャッシュの最大保持時間（300 秒）・安全余裕・上限件数・署名の同時実行数は、環境で変える必要がないためコード上の定数を推奨します（環境変数にしない）。

### 7.2 インフラスクリプト（`infra/env.sh` への追加案。今回は変更しない）

| 変数 | 用途 | 置き場所 |
| --- | --- | --- |
| `IMAGE_BUCKET` | 画像バケット名（`<PROJECT_ID>-furima-images`） | `env.sh` にはプレースホルダー（`your-image-bucket`）を **`env.local.sh` を読み込む前に**定義し、実値は `env.local.sh` に書く。手順やスクリプトの中で上書きしない |
| `FIREBASE_PROJECT_ID` | 既定は `${PROJECT_ID}` | `env.sh` の `env.local.sh` 読み込み**後**に `export FIREBASE_PROJECT_ID="${FIREBASE_PROJECT_ID:-$PROJECT_ID}"` |

### 7.3 フロントエンド（参考。FE リポジトリで管理）
§3.3 の `VITE_FIREBASE_*`。秘密ではないが環境固有値なので Vercel の環境変数と `.env.local` に置く。既存の `VITE_API_BASE_URL` は変更なし。

---

## 8. `infra/` スクリプトの変更案（承認後に別途実施。今回は作成・変更しない）

承認後に、次の変更を 1 つの PR で行うことを提案します。

### 8.1 `infra/env.sh`
§7.2 の変数をプレースホルダーで追加。

### 8.2 `infra/setup_auth_storage.sh`（新規。既存の `setup_gcp.sh` は再実行しない）

Firebase・GCS・署名用 IAM の初期設定は、**既存の `setup_gcp.sh` に追加して再実行するのではなく、独立した `infra/setup_auth_storage.sh` に分離します。**
`setup_gcp.sh` は Cloud SQL・シークレット・プロジェクト単位のロール付与を含み、再実行の影響範囲が広いためです（`gcloud config set project` で gcloud の既定の設定も変更します）。

`setup_auth_storage.sh` の要件:
- `#!/usr/bin/env bash` / `set -euo pipefail`。最初に §0.4 の事前確認（プレースホルダー検出・アカウントとプロジェクトの確認・`yes` の入力）を行う。
- `gcloud config set project` を使わず、すべてのコマンドに `--project="${PROJECT_ID}"` を付ける。
- 存在確認は `set +e` で終了コードを受け取り、「成功＝存在（所属・設定・権限を確認）」「非ゼロ終了＝停止」とする。エラー出力の文字列（`404`・`not found` など）による自動判定は行わない。未作成と確定できる場合も、人が判断し承認を得てから作成する（§4.2.1・§4.4）。存在確認と作成を無条件に続けて実行しない。
- 既存のバケット・ロールがある場合は、所属・設定・権限が期待どおりかを確認し、**不一致なら何も変更せずに停止**する（§4.2.2）。
- 処理内容: API の有効化（`iamcredentials.googleapis.com`・`storage.googleapis.com`）→ §4.2 のバケット作成 → §4.4 のカスタムロールとバケット単位の付与 → §5.2 の signBlob 単独ロールと SA 自身への付与。
- 変更前に IAM ポリシーの控えをリポジトリの外に保存する（§10.3）。
- プロジェクト単位のロール付与は行わない。
- Firebase の設定（§3.2・§3.3）はコンソールでの操作のため、スクリプト化しない。

### 8.3 `infra/deploy_backend.sh`（環境変数・シークレットの消失防止）

現状、`--set-env-vars` と `--set-secrets` はどちらも**リストにないものを削除して置き換えます**（`--set-env-vars` は公式に「破壊的な操作」と記載。`--set-secrets` は既存のシークレットを消して新しく設定する、と記載）。

**方針: スクリプトを環境変数・シークレットの唯一の正とし、デプロイ前に差分を検出して中断する。**

1. **追加する環境変数をスクリプトのリストに入れる**: `--set-env-vars` に `GCS_BUCKET_NAME=${IMAGE_BUCKET}` と `FIREBASE_PROJECT_ID=${FIREBASE_PROJECT_ID}` を追加する。
   `--set-secrets` は `DB_PASS=db-pass:latest` のまま（今回シークレットは増えない）。
2. **デプロイ前チェック（読み取りのみ）を追加する**:
   - `gcloud run services describe "${SERVICE_NAME}" --project="${PROJECT_ID}" --region="${REGION}" --format=json` で、現在のサービスの環境変数名とシークレット参照（環境変数名 → シークレット名:バージョン）を取得する。
   - スクリプトのリストに**ない**環境変数名・シークレット参照が現在のサービスにあれば、**名前だけを表示して中断**する（値は表示しない）。コンソールや `--update-*` で追加された設定を、次のデプロイで黙って消さないため。
   - `FIREBASE_AUTH_EMULATOR_HOST` が現在のサービスにある場合も中断する（§3.6.2）。
   - 初回（サービスが存在しない）のときだけチェックを省略する。403・通信障害は中断。
3. **代替案**（採用しない理由つき）: `--update-env-vars`・`--update-secrets` に切り替えると既存の設定は消えなくなる（公式確認済み）が、不要になった変数が残り続け、
   スクリプトから実際の設定がわからなくなる。また `INSTANCE_CONNECTION_NAME` などを毎回指定する既存の運用と混ざるため、上記の「唯一の正＋差分検出」を推奨する。
4. 画像処理（Pillow）でメモリが不足する場合はメモリ（現在 512Mi）の見直しが必要になる可能性があります（BE-03 の計測次第。💴）。

---

## 9. 承認後の検証手順

### 9.1 現状の確認（🔍 READ のみ。実行にはユーザーの承認（P-1）が必要）

```bash
# §0.4 の事前確認を実行済みであること
gcloud services list --enabled --project="${PROJECT_ID}" \
  --filter='config.name:(iamcredentials.googleapis.com storage.googleapis.com identitytoolkit.googleapis.com securetoken.googleapis.com)'
gcloud iam service-accounts describe "${SA_EMAIL}" --project="${PROJECT_ID}" --format='value(email,disabled)'
gcloud iam service-accounts keys list --iam-account="${SA_EMAIL}" --project="${PROJECT_ID}" --managed-by=user   # 0 件であること
# SA のプロジェクト単位のロール（C-4）
gcloud projects get-iam-policy "${PROJECT_ID}" --flatten='bindings[].members' \
  --filter="bindings.members:serviceAccount:${SA_EMAIL}" --format='table(bindings.role)'
# SA リソースの IAM ポリシー（C-4）
gcloud iam service-accounts get-iam-policy "${SA_EMAIL}" --project="${PROJECT_ID}" --format=json
# 操作者自身の実効権限の目安（C-3。グループ経由の付与は表示されないため、足りなければ管理者に確認）
gcloud projects get-iam-policy "${PROJECT_ID}" --flatten='bindings[].members' \
  --filter="bindings.members:user:$(gcloud config get-value account 2>/dev/null)" --format='table(bindings.role)'
gcloud storage buckets list --project="${PROJECT_ID}" --format='value(name)'
gcloud run services describe "${SERVICE_NAME}" --project="${PROJECT_ID}" --region="${REGION}" \
  --format='yaml(spec.template.spec.serviceAccountName)'
```

- どのコマンドも、403・通信障害で失敗した場合は「存在しない」「権限がない」と判断せず、原因を確認するまで先に進みません。
- 出力にはプロジェクト ID・メールアドレスが含まれます。レポートや PR に貼らないでください。

### 9.2 バケットと権限の確認（設定後）

| # | 確認内容 | 方法 | 期待結果 |
| --- | --- | --- | --- |
| 1 | 所属プロジェクト | `buckets describe`（§4.2.2） | プロジェクト番号が一致 |
| 2 | 公開アクセス防止 | `buckets describe` | `enforced` |
| 3 | 均一なアクセス | `buckets describe` | 有効 |
| 4 | 公開されていない | `buckets get-iam-policy` | `allUsers` / `allAuthenticatedUsers` がない |
| 5 | 匿名アクセスの拒否 | テスト用オブジェクトに `curl https://storage.googleapis.com/<bucket>/<key>`（認証なし） | 401 / 403 |
| 6 | SA の権限がバケットに限定 | `projects get-iam-policy` | `furima-api-sa` にプロジェクト単位の storage・Token Creator のロールがない |
| 7 | 署名権限が SA リソースに限定 | `service-accounts get-iam-policy` | `furima-api-sa` 自身に `furimaSignBlobOnly` だけが付与されている |
| 8 | キーがない | `service-accounts keys list --managed-by=user` | 0 件 |

### 9.3 実環境での正常系の検証（✋。BE-02・BE-03 前半 PR のマージ後、Cloud Run 上で実施）

**実環境では正常系だけを確認します。** IAM の異常系は §9.4 のモックテストで確認します（M-03）。

| # | 確認内容 | 期待結果 |
| --- | --- | --- |
| 1 | Cloud Run 上で `GCS_SIGNING_SERVICE_ACCOUNT` なしで URL を発行できる | 発行できる（できなければ §5.5 のとおり変数を設定） |
| 2 | 発行した URL でテスト画像を取得できる | 200 |
| 3 | URL の有効期限（`X-Goog-Expires`）が 900 | 900 |
| 4 | 期限後（900 秒超）に同じ URL | 400 / 403 |
| 5 | URL の `X-Goog-Credential` が `furima-api-sa` | 一致（値は記録に残さない） |
| 6 | 本番 FE でログインし、認証が必要な API が 200 になる（追加の IAM ロールなしで ID トークンを検証できる） | 200 |
| 7 | §6.3 の計測 | 結果を §6.4 の基準で判断し、R1-1 を確定 |

- 検証用のテスト画像は検証後に削除します（✋）。
- **本番の SA から署名権限を外して異常系を確かめる手順は行いません。** IAM のポリシーは SA ごとに 1 つで、**別のリビジョンで試しても同じ SA を使う既存のサービス（本番のトラフィックを受けているリビジョン）に影響します**。

### 9.4 IAM 異常系のモックテスト（BE-03 の pytest。実環境に接続しない）

| # | 状況（モックで再現） | 期待結果 |
| --- | --- | --- |
| 1 | signBlob が IAM の 403（権限なし）を返す | 503 `storage_unavailable`（共通エラー形式） |
| 2 | アクセストークンの更新が失敗する／タイムアウトする | 503 `storage_unavailable` |
| 3 | 署名処理が全体の時間の上限を超える | 503 `storage_unavailable` |
| 4 | 上記のすべて | ログに URL・アクセストークン・署名・上流のエラー本文が出ない（`caplog` で確認。型名・分類・ステータスのみ） |
| 5 | 閲覧権限のない商品 | `signed_url()` が呼ばれない（キャッシュ導入時はキャッシュからも返らない） |

---

## 10. 失敗時の復旧手順（M-05）

### 10.1 復旧方法の一覧

**復旧手順に含めないもの**: 共有 API の無条件の無効化（`gcloud services disable`）、プロジェクトの削除、バケットの削除、他の人・他の用途の IAM バインディングの削除、`set-iam-policy` によるポリシー全体の上書き。

| 障害 | 主な症状 | 確認すること | 復旧方法 |
| --- | --- | --- | --- |
| **Firebase ログイン失敗**（FE） | ポップアップが閉じる・`auth/unauthorized-domain`・`auth/api-key-not-valid` など | 承認済みドメイン（C-7）、Google プロバイダーの有効化、API キーのリファラー・API の制限（`identitytoolkit`・`securetoken` が許可されているか。C-8）、Vercel の `VITE_FIREBASE_*` | 不足しているドメイン・API を**追加**する（✋）。制限を全部外す・プロバイダーを増やすことはしない |
| **Firebase 検証失敗**（BE。401 / 503） | 正しいトークンでも 401、または 503 `auth_unavailable` | `projectId` が FE の `projectId` と一致するか、`FIREBASE_AUTH_EMULATOR_HOST` が設定されていないか、公開鍵の取得に失敗していないか（ログの分類） | 環境変数を `deploy_backend.sh` で直して再デプロイ。直前に正常だったリビジョンがあればトラフィックを戻す（下記） |
| **署名失敗**（503 `storage_unavailable`） | 画像付きの API が 503 | `iamcredentials.googleapis.com` が有効か、`furima-api-sa` 自身に `furimaSignBlobOnly` が付与されているか（§9.2 #7）、SA のメールが取得できているか（§5.5）、IAM の反映待ちではないか | 不足している付与だけを追加（✋）。Cloud Run 上でメールが取れない場合は `GCS_SIGNING_SERVICE_ACCOUNT` を設定。**プロジェクト単位の Token Creator 付与で「とりあえず直す」ことはしない** |
| **GCS 権限不足**（アップロード・削除の 403） | アップロード・削除が 503 | バケットの IAM に `furimaImageObjectRW` が付与されているか、ロールに 3 権限が入っているか、対象のバケット名（`GCS_BUCKET_NAME`）が正しいか | バケット単位の付与を追加・修正（✋）。`objectAdmin` やプロジェクト単位のロールで代替しない |
| **Cloud Run デプロイ失敗** | `gcloud run deploy` がエラー、新しいリビジョンが起動しない、起動後に 5xx が増える | `gcloud run revisions list` で直前の正常なリビジョンと、現在のトラフィックの割り当て。C-9 で記録した変更前の配分・追従設定 | 新リビジョンが起動しなかった場合はトラフィックは移らない見込み【実環境未検証】（V-7）。起動後に問題が出た場合は、**原則として C-9 で記録した変更前のトラフィック配分と追従方針を復元する**（§10.2）。特定リビジョンへの 100% の切り戻しは、変更前がその構成だった場合か、緊急対応として明示的に承認された場合に限る。原因を直してから再デプロイ |
| **環境変数・シークレットの消失** | 再デプロイ後に 503（認証・ストレージ・DB）、`/health/db` の失敗 | 直前の正常なリビジョンの環境変数名・シークレット参照（§10.2。値は共有しない） | ①C-9 で記録した変更前のトラフィック配分と追従方針を復元する（§10.2。リビジョンは作成時の設定を保持しているため、変更前のリビジョンに戻れば設定も元に戻る）→ ②`deploy_backend.sh` のリストに不足分を追加 → ③§8.3 の差分チェックを通して再デプロイ。手作業の `--update-env-vars` は一時的な応急処置としてのみ使い、必ずスクリプトにも反映する |
| **IAM 誤設定**（対象・ロールの誤り） | 想定外の主体・リソースに付与した | §10.3 の控えと現在のポリシーの差分 | **今回追加したバインディングだけ**を `remove-iam-policy-binding` で取り消す（§10.3）。カスタムロール自体は削除しない（削除しても復元・同名の再作成に制約があるため、付与の取り消しで十分） |
| **画像の誤削除** | 画像が 404 になる | 論理削除の保持期間内（既定 7 日）か | 管理者の認証情報で論理削除から復元（§10.4）。DB の参照と整合することを確認 |

### 10.2 Cloud Run: 変更前のトラフィック配分への復帰（✋）

**作業前（C-9）に記録するもの**（リポジトリの外に保存し、共有しない）:
- 変更前のトラフィック配分（リビジョンごとの割合）
- 最新リビジョンへの追従設定（`spec.traffic` に `latestRevision: true` の項目があるか、その割合）
- 直前の正常なリビジョン名と、その環境変数名・シークレット参照

```bash
# 🔍 READ: リビジョンの一覧、変更前のトラフィック配分と追従設定（作業前に控えておく。C-9）
gcloud run revisions list --service="${SERVICE_NAME}" --project="${PROJECT_ID}" --region="${REGION}"
gcloud run services describe "${SERVICE_NAME}" --project="${PROJECT_ID}" --region="${REGION}" \
  --format='yaml(spec.traffic,status.traffic)'
# 🔍 READ: 正常なリビジョンの環境変数名・シークレット参照（値を含むので共有しない）
gcloud run revisions describe "<正常なリビジョン名>" --project="${PROJECT_ID}" --region="${REGION}" \
  --format='yaml(spec.containers[0].env)'
```

**復旧の方針: 原則として、C-9 で記録した変更前の配分と追従方針を復元する。**

| 変更前の構成（C-9） | 復旧方法（すべて 🛠 CHANGE / ✋） |
| --- | --- |
| 特定のリビジョンに 100%（追従なし） | そのリビジョンに 100% を戻す: `--to-revisions="<変更前のリビジョン名>=100"` |
| 複数のリビジョンに分割（追従なし） | 記録した割合のとおりに戻す: `--to-revisions="<rev-a>=<x>,<rev-b>=<y>"`（合計 100） |
| 最新リビジョンに 100% 追従（`latestRevision: true`） | 問題のある新リビジョンが最新のため、そのまま `--to-latest` では戻らない。**緊急対応として明示的に承認された場合に限り**、直前の正常なリビジョンへ一時的に 100% を割り当てる。原因を直して再デプロイし、正常を確認した後、元の運用方針が「最新に追従」であることを C-9 の記録で確認してから `--to-latest` で追従を復元する |
| 上記以外（追従と固定の混在など） | 停止して報告し、復元方法を別途判断する |

```bash
# 🛠 CHANGE / ✋: 変更前の配分の復元、または承認済みの緊急切り戻し（<...> は C-9 の記録から）
gcloud run services update-traffic "${SERVICE_NAME}" --project="${PROJECT_ID}" --region="${REGION}" \
  --to-revisions="<リビジョン名>=<割合>[,<リビジョン名>=<割合>]"

# 🛠 CHANGE / ✋: 最新への追従を復元（元の運用方針が「最新に追従」だったと確認できた場合のみ）
gcloud run services update-traffic "${SERVICE_NAME}" --project="${PROJECT_ID}" --region="${REGION}" \
  --to-latest
```

- **特定リビジョンへの 100% の切り戻しは、変更前がその構成だった場合、または緊急対応として明示的に承認された場合に限ります。** それ以外で固定すると、以降のデプロイの挙動が変わるおそれがあります。
- `--to-latest` は、C-9 の記録で元の運用方針が「最新に追従」だったことを確認してから使います（問題のある新リビジョンが最新のままの間は使わない）。
- 復元後に `spec.traffic`・`status.traffic` を再取得し、C-9 の記録と一致すること（または承認された緊急構成であること）を確認し、`/health`・`/health/db`・`/health/gemini` を確認します。
- 公式仕様の確認と実環境での検証の区別:
  - 公式確認済み: `update-traffic --to-revisions` によるトラフィックの割り当て、トラフィックを戻すとルーティングがすぐに切り替わりデプロイ時のヘルスチェックは再実行されないこと。
  - 【公式未確認】（N-8）: 特定リビジョンに固定した状態で `deploy_backend.sh` を実行したとき、新リビジョンにトラフィックが移らないという仕様、および `--to-latest` の正確な挙動。
  - 【実環境未検証】（V-7）: 上記の挙動を本番相当の環境で確かめたこと。再デプロイ後は必ず `spec.traffic`・`status.traffic` を確認し、想定と異なれば停止して報告します。
- 正常なリビジョンのシークレット参照が `db-pass:latest` の場合、そのリビジョンは起動時点の最新バージョンを読みます（シークレットを更新していなければ影響なし）。

### 10.3 IAM: 変更前の控えと、今回追加したバインディングだけの取り消し（✋）

```bash
# 🔍 READ: 変更前の控え（リポジトリの外。例: スクラッチ用のディレクトリ。共有しない）
BACKUP_DIR="<リポジトリ外のディレクトリ>"
gcloud iam service-accounts get-iam-policy "${SA_EMAIL}" --project="${PROJECT_ID}" --format=json > "${BACKUP_DIR}/sa-policy.before.json"
gcloud storage buckets get-iam-policy "gs://${IMAGE_BUCKET}" --project="${PROJECT_ID}" --format=json > "${BACKUP_DIR}/bucket-policy.before.json"   # バケット作成後

# 🔑 IAM / ✋: 今回追加したバインディングだけを取り消す（追加時と同じ member・role を指定）
gcloud iam service-accounts remove-iam-policy-binding "${SA_EMAIL}" --project="${PROJECT_ID}" \
  --member="serviceAccount:${SA_EMAIL}" --role="projects/${PROJECT_ID}/roles/furimaSignBlobOnly"
gcloud storage buckets remove-iam-policy-binding "gs://${IMAGE_BUCKET}" --project="${PROJECT_ID}" \
  --member="serviceAccount:${SA_EMAIL}" --role="projects/${PROJECT_ID}/roles/furimaImageObjectRW"
```

- 控えのファイルから `set-iam-policy` でポリシー全体を書き戻すことはしません（その間に他の人が加えた変更を消してしまうため）。差分の確認にだけ使います。
- 署名権限を取り消すと、本番の画像 URL の発行がすべて 503 になります。取り消しは誤設定の修正のときだけ行い、検証目的では行いません（§9.3）。

### 10.4 GCS: 論理削除からの復元（✋。管理者の認証情報）

```bash
# 🔍 READ: 論理削除されたオブジェクトの一覧（storage_key で絞る）
gcloud storage ls --soft-deleted "gs://${IMAGE_BUCKET}/images/<uuid>.*" --project="${PROJECT_ID}"
# 🛠 CHANGE / ✋: 復元（同じバケットに新しい世代として作成される。公式確認済みのコマンド）
gcloud storage restore "gs://${IMAGE_BUCKET}/images/<uuid>.<ext>#<GENERATION>" --project="${PROJECT_ID}"
```

- 復元には `storage.objects.restore` と `storage.objects.create` が必要です（公式確認済み）。`furima-api-sa` には付与せず、管理者が実行します。
- 同名の生きたオブジェクトがある場合、復元で上書きされます（公式確認済み）。`images/{uuid4}` は再利用しないため通常は起きませんが、実行前に存在を確認します。
- 保持期間（既定 7 日）を過ぎたものは復元できません。

---

## 11. 引き継ぎ事項

### DB-01（`app/config.py`・`.env.example`）
- **現在の共通設定のままで問題ありません**（`firebase_project_id`・`gcs_bucket_name`・`gcs_signing_service_account`・`image_signed_url_ttl_seconds`（既定 900、60〜3600））。追加の変更依頼はありません。

### BE-02（認証）
- **Firebase の初期化の同時実行対策**: 初回の同時リクエストで `initialize_app` が二重に呼ばれないよう、ロックと既存アプリの確認を行う（§3.4）。
- **固定のプロジェクト ID**: ADC で初期化し、`projectId` を常に明示する（`FIREBASE_PROJECT_ID` → `GOOGLE_CLOUD_PROJECT` の値）。環境変数による暗黙の決定に頼らない。キーファイル・`GOOGLE_APPLICATION_CREDENTIALS` を前提にしない。
- **Emulator の拒否**: `FIREBASE_AUTH_EMULATOR_HOST` が設定されていたら、どの環境でも認証を拒否して 503 `auth_unavailable`。回帰テストを追加する（§3.6.2）。
- **401 と 503 の区別**: トークンの不正・期限切れなど利用者側の問題は 401、公開鍵の取得失敗・プロジェクト ID 未設定・Emulator 設定の検出など基盤側の問題は 503 `auth_unavailable`（api-contract.md §1.3）。
- `check_revoked=False`。Cloud Run の SA に追加の権限は不要の見込み（§9.3 #6 で確認）。
- 自動テストはフェイク・モックのみ。`firebase-admin` のバージョンを固定し、そのバージョンで標準のユーザー ADC による通常の検証ができるかを手動で確認して PR に記録する（§3.6.1）。できない場合は Desktop OAuth クライアントの ADC を案内する（作成は P-15）。

### BE-03（画像・ストレージ）
- **画像の上書き防止**: `upload_from_string(..., if_generation_match=0)`。オブジェクト名は `images/{uuid4}.{ext}` で再利用しない。
- **限定的な GCS 権限**: SA の権限は画像バケットの `storage.objects.create/get/delete` だけ。一覧・メタデータ更新・バケット取得（`get_bucket`）をしない実装にする（§4.3・§4.4）。
- **署名処理の同時実行制限**: リクエスト単位とプロセス全体の両方で上限を設ける（§5.3・§6.2）。
- **タイムアウト**: アクセストークンの更新・署名・リトライを含めた全体の時間に上限を設け、超えたら 503 `storage_unavailable`（§5.3）。
- **IAM 異常系のモックテスト**: 403 → 503 `storage_unavailable`、ログに秘密情報が出ないこと（§9.4）。
- **回収処理**: `cleanup_images.py` は管理者の認証情報で実行する前提（Cloud Run の SA に一覧の権限はない）。既定は確認モード（§4.5）。
- **キャッシュ時の権限確認**: キャッシュは §6.2 の条件（最大 300 秒、実際の署名開始時刻と満了時刻、残り 600 秒＋安全余裕、TTL 600 秒以下で無効）で `ImageStorage.signed_url` の内部に閉じ込め、閲覧権限は毎回確認する。導入の要否は §6.4 の計測後に決める（それまでは導入しないか、無効にできる形で実装）。
- URL・トークンをログに出さない。`firebase-admin` と `google-cloud-storage` のバージョン衝突を `pip check` で確認。

### BE-04・ML-02
- サムネイルは `ImageStorageDep.signed_url` を使い、閲覧権限の確認は呼び出し側（services）で毎回行う。キャッシュの有無に依存しない。

### FE（FE-02〜FE-05）
- §3.3 の `VITE_FIREBASE_*` を Vercel と `.env.local` に設定（値は承認後に Firebase コンソールで取得して共有）。
- ログインは Google のみを推奨案とするが、FE-02 との整合確認と全体管理側の決定（U-1）までは確定ではない。Vercel のプレビュー環境ではログインできない可能性がある（§3.2）。
- 画像 URL の期限切れ時は元のリソースを 1 回だけ再取得（api-contract.md §2.1）。URL の残りは最短 10 分。

---

## 12. ユーザーの承認が必要な操作

| # | 操作 | 区分 | 対象 |
| --- | --- | --- | --- |
| P-1 | `gcloud auth login` 後の事前確認・現状確認（§0.4・§0.5・§9.1） | 🔍 ✋（本番プロジェクトへのアクセス） | プロジェクト |
| P-2 | 既存の GCP プロジェクトに Firebase を追加 | 🛠 💴（Blaze として扱われる見込み。§3.7）✋ | プロジェクト |
| P-3 | Google プロバイダーの有効化・承認済みドメインの設定（**U-1 の確定後**） | 🛠 ✋ | Firebase Auth |
| P-4 | ウェブアプリの登録（`firebaseConfig` の発行）・ブラウザキーの制限 | 🛠 ✋ | Firebase / API キー |
| P-5 | `iamcredentials.googleapis.com`（必要なら `storage.googleapis.com`）の有効化 | 🛠 ✋ | プロジェクト |
| P-6 | 画像バケットの作成（公開アクセス防止・均一なアクセス） | 🛠 💴 ✋ | GCS |
| P-7 | カスタムロール `furimaImageObjectRW` の作成 | 🔑 🛠 ✋ | IAM |
| P-8 | バケットへの `furimaImageObjectRW` の付与（`furima-api-sa`） | 🔑 ✋ | バケットの IAM |
| P-9 | **(a) signBlob 単独のカスタムロール `furimaSignBlobOnly` の作成、(b) `furima-api-sa` 自身の SA リソースへの付与**（自身への付与でも新しい署名能力が加わる。§5.2.2）。推奨構成を使えない場合の Token Creator の付与は別途承認 | 🔑 🛠 ✋ | IAM / SA の IAM |
| P-10 | `infra/*.sh` の変更（§8: `env.sh`・`setup_auth_storage.sh` の新規作成・`deploy_backend.sh`） | リポジトリの変更 ✋ | infra |
| P-11 | 環境変数を追加して Cloud Run に再デプロイ | 🛠 💴 ✋ | Cloud Run |
| P-12 | 実環境での正常系の検証・性能の計測（§9.3・§6.3）、テスト画像のアップロードと削除 | 🛠 💴 ✋ | Cloud Run / GCS |
| P-13 | （任意）開発用バケット・開発用 SA の作成と開発者への権限付与（§5.4 方法 B） | 🛠 🔑 💴 ✋ | GCS / IAM |
| P-14 | 本番での `cleanup_images.py --execute` の実行 | 🛠 ✋（データ削除） | DB / GCS |
| P-15 | （任意）Desktop OAuth クライアントの作成（§3.6.1。必要になった場合のみ） | 🛠 ✋ | GCP の OAuth クライアント |
| P-16 | 障害時の復旧操作（§10: トラフィックの切り戻し・今回追加した IAM バインディングの取り消し・論理削除からの復元） | 🛠 🔑 ✋ | Cloud Run / IAM / GCS |

---

## 13. 未解決事項・未確認事項

### 13.1 決定が必要な事項

| # | 事項 | 現在の案 | 決める人・時期 |
| --- | --- | --- | --- |
| U-1 | 認証プロバイダー（ARCH-01 に指定がない） | Google のみ（推奨案。未確定） | 全体管理側（FE-02 との整合確認の後、P-3 の前） |
| U-2 | `GCS_SIGNING_SERVICE_ACCOUNT` の要否（R1-8） | 任意・Cloud Run では設定しない | §9.3 の検証後に確定 |
| U-3 | キャッシュの導入（R1-1） | §6.4 の基準で判断 | §6.3 の計測後 |
| U-5 | Firebase 追加時の料金プランの扱い | Blaze として扱われる見込み。Identity Platform にはアップグレードしない | ユーザー（P-2 の前） |
| U-6 | ローカルで実際の GCS を使うか（§5.4 方法 B） | 既定は使わない | ユーザー・BE-03 |
| U-7 | 計測の実行方法（Cloud Run ジョブか一時リビジョンか） | 承認時に決める | ユーザー |
| U-8 | `cleanup_images.py` を本番で実行する手順（Cloud SQL への接続方法を含む） | 別途承認された手順で行う | BE-03・ユーザー |
| U-9 | `.gitignore` に `client_secret*.json` を追加するか | 追加を推奨（別タスク） | ユーザー |

### 13.2 公式情報で未確認の事項【公式未確認】

| # | 事項 | 影響する箇所 |
| --- | --- | --- |
| N-1 | IAM Credentials API（signBlob）の料金と具体的なクォータ値 | §3.7・§6.1・§6.4 |
| N-2 | `roles/iam.serviceAccountTokenCreator` に含まれる権限の完全な一覧 | §5.2.3（簡易代替案） |
| N-3 | （解決済み）カスタムロールで `iam.serviceAccounts.signBlob` を使えるか → 公式資料で `SUPPORTED` と確認済み。作成前の §5.2.4 の 🔍 による確認は維持 | §5.2 |
| N-4 | GCS の保存・操作・下り転送の単価と無料枠（料金ページを取得できず） | §3.7 |
| N-5 | 請求先アカウントがリンク済みのプロジェクトに Firebase を「追加した時点」の料金プランの扱い（リンク時に Blaze へ自動で切り替わることは確認済み） | §3.1・§3.7 |
| N-6 | Firebase の承認済みドメインにワイルドカードを登録できないこと | §3.2 |
| N-7 | Identity Platform を使わない Firebase Authentication に日次の利用上限が適用されるか | §3.7 |
| N-8 | Cloud Run でトラフィックを特定リビジョンに固定した後の再デプロイでのトラフィックの扱い、`update-traffic --to-latest` の正確な挙動 | §10.1・§10.2 |

### 13.3 実環境で未検証の事項【実環境未検証】

| # | 事項 | 確認方法 |
| --- | --- | --- |
| V-1 | 固定する `firebase-admin` のバージョンで、標準のユーザー ADC による `check_revoked=False` の検証ができるか | BE-02 の手動確認（§3.6.1） |
| V-2 | Cloud Run の実行 SA で、追加の IAM ロールなしに ID トークンを検証できるか | §9.3 #6 |
| V-3 | 固定する `google-cloud-storage` で、`service_account_email`＋`access_token` を渡すと signBlob で署名されるか | §9.3 #1 |
| V-4 | Cloud Run 上で ADC から実行 SA のメールを取得できるか | §9.3 #1・#5 |
| V-5 | signBlob の HTTP 呼び出しにタイムアウトを指定できるか | BE-03 の実装時 |
| V-6 | gcloud のエラー出力の形式（自動判定には使わない）、`buckets describe` の出力フィールド名、`roles describe` の `deleted`・`includedPermissions` の出力形式 | §4.2.1・§4.2.2・§4.4 の初回実行時（判定できなければ停止） |
| V-7 | 起動に失敗した新リビジョンにトラフィックが移らないこと、固定後の再デプロイでのトラフィックの扱い、変更前の配分・追従設定（`spec.traffic`）を記録どおりに復元できること（公式仕様の確認は N-8 で別に扱う） | §10.2（作業前の記録は C-9） |
| V-8 | 方法 B（なりすまし ADC）での署名、開発用 SA 自身に署名権限が必要か | P-13 を実施する場合のみ |
| V-9 | 署名の性能（p50・p95・IAM 呼び出し回数・エラー数） | §6.3 |
