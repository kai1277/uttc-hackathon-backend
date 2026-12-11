"""管理者用: Gemini（Vertex AI）への実推論による疎通確認。HTTP には公開しない。

    cd backend
    python -m scripts.check_gemini --run-inference

- `--run-inference` を付けたときだけ実際に推論する（Vertex AI の利用料金が発生し得る）。
- 設定・タイムアウト（既定 30 秒）・Vertex AI の接続方法はアプリと同じ
  （app.config.Settings / app.integrations.gemini.GeminiClient）を使う。
- 生成結果・プロジェクト ID・認証情報・上流の例外詳細は出力しない。

終了コード: 0 = 成功 / 1 = 推論に失敗 / 2 = 実行しなかった（オプション不足・未設定・設定エラー）
"""

import argparse
import sys

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_NOT_RUN = 2

# 最小限の固定プロンプト（出力トークンを抑える）
PROMPT = "「OK」とだけ返してください。"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.check_gemini",
        description="Gemini（Vertex AI）に実際に推論リクエストを送り、疎通を確認する（管理者用）。",
    )
    parser.add_argument(
        "--run-inference",
        action="store_true",
        help="実際に Gemini で推論する（利用料金が発生する可能性があります）",
    )
    args = parser.parse_args(argv)

    if not args.run_inference:
        print(
            "実推論は行いませんでした。実行するには --run-inference を付けてください"
            "（Vertex AI の利用料金が発生する可能性があります）。"
        )
        return EXIT_NOT_RUN

    from app.config import get_settings
    from app.integrations.gemini import GeminiClient, GeminiError, timeout_ms

    try:
        settings = get_settings()
    except Exception:  # noqa: BLE001  検証エラーには設定値が含まれ得るので出力しない
        print("NG: 設定を読み込めませんでした（環境変数 / backend/.env を確認してください）。")
        return EXIT_NOT_RUN

    client = GeminiClient(settings)
    if not client.is_configured:
        print("NG: Gemini not configured（GOOGLE_CLOUD_PROJECT が未設定です）。")
        return EXIT_NOT_RUN

    print(
        f"Gemini に推論リクエストを送信します: model={settings.gemini_model} "
        f"location={settings.google_cloud_location} timeout_ms={timeout_ms(settings)}"
    )
    try:
        reply = client.generate_text(PROMPT)
    except GeminiError as e:
        # 詳細は出さない（型名のみ。安全な分類・ステータスは GeminiClient がログに出す）
        print(f"NG: 推論に失敗しました（error_type={e.cause_type}）。")
        return EXIT_FAILED
    if not reply:
        print("NG: 空の応答が返りました。")
        return EXIT_FAILED
    print(f"OK: 応答を受信しました（{len(reply)} 文字）。")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
