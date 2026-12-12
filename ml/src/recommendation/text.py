"""テキスト前処理: NFKC 正規化・小文字化・空白の正規化・商品名と説明文の結合.

ブランド名・型番・サイズ（例: "iPhone 13"、"26.5cm"、"128GB"）を除去しない。記号も残す
（"S/M/L"、"2-in-1" などが型番・サイズの一部であるため）。
"""

from __future__ import annotations

import re
import unicodedata

_WS = re.compile(r"\s+")


def normalize_text(text: str | None) -> str:
    """NFKC → 小文字化 → 連続空白（改行・全角空白を含む）を 1 個の半角空白に圧縮して前後を除去."""
    if not text:
        return ""
    s = unicodedata.normalize("NFKC", str(text))
    s = s.lower()
    return _WS.sub(" ", s).strip()


def build_text(name: str | None, description: str | None) -> str:
    """商品名と説明文を正規化して結合する（空の項目は詰める）."""
    parts = [normalize_text(name), normalize_text(description)]
    return " ".join(p for p in parts if p)
