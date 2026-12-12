# ruff: noqa: E501  （商品カタログはデータ表のため、全角文字を含む長い行を許容する）
"""ML-02-B 用の合成日本語商品データの生成（**合成データ**。実在の出品・EC サイトのデータではない）.

- 商品名・説明文はすべてテンプレートと乱数で生成した架空のもの。ブランド名・製品名は商品属性として
  一般的な名称を用いるが、実在の出品・価格・レビューを再現したものではない。
- 列はアプリの商品 API（`ItemDetail`）に合わせる: item_id, name, description, category, brand,
  condition, price, status, created_at。
- 評価用の正解ラベル（product_type: 商品種類、related_group: 用途の近いグループ）は
  **別ファイル**（labels）に分け、学習特徴量には含めない。
- 同じ seed と件数なら同じデータを返す（`random.Random(seed)` のみを使用）。
"""

from __future__ import annotations

import csv
import datetime as dt
import random
from dataclasses import dataclass
from pathlib import Path

CONDITIONS = ["new", "like_new", "good", "fair", "poor", "very_poor"]
CONDITION_WEIGHTS = [0.15, 0.25, 0.3, 0.17, 0.09, 0.04]
STATUSES = ["listed", "reserved", "sold", "withdrawn"]
STATUS_WEIGHTS = [0.70, 0.05, 0.20, 0.05]

ITEM_FIELDS = [
    "item_id", "name", "description", "category", "brand", "condition", "price", "status",
    "created_at",
]
LABEL_FIELDS = ["item_id", "product_type", "related_group"]

# ブランドの表記揺れ（canonical → 商品名に現れる表記）
BRAND_ALIASES: dict[str, list[str]] = {
    "Apple": ["Apple", "アップル", "apple"],
    "Google": ["Google", "グーグル"],
    "Samsung": ["Samsung", "サムスン", "SAMSUNG"],
    "Sony": ["SONY", "ソニー", "Sony"],
    "Sharp": ["SHARP", "シャープ"],
    "Nike": ["NIKE", "ナイキ", "nike"],
    "adidas": ["adidas", "アディダス"],
    "ASICS": ["ASICS", "アシックス"],
    "New Balance": ["New Balance", "ニューバランス", "NB"],
    "REGAL": ["REGAL", "リーガル"],
    "THE NORTH FACE": ["THE NORTH FACE", "ノースフェイス", "TNF"],
    "MONCLER": ["MONCLER", "モンクレール"],
    "UNIQLO": ["UNIQLO", "ユニクロ"],
    "Champion": ["Champion", "チャンピオン"],
    "COACH": ["COACH", "コーチ"],
    "Longchamp": ["Longchamp", "ロンシャン"],
    "Dyson": ["dyson", "ダイソン", "Dyson"],
    "Panasonic": ["Panasonic", "パナソニック"],
    "Makita": ["makita", "マキタ"],
    "ZOJIRUSHI": ["ZOJIRUSHI", "象印"],
    "TIGER": ["TIGER", "タイガー"],
    "Bose": ["BOSE", "ボーズ", "Bose"],
    "Anker": ["Anker", "アンカー"],
    "ELECOM": ["ELECOM", "エレコム"],
    "Spigen": ["Spigen", "シュピゲン"],
    "Lenovo": ["Lenovo", "レノボ"],
    "Dell": ["DELL", "デル"],
    "LG": ["LG"],
    "Logicool": ["Logicool", "ロジクール", "logi"],
    "PFU": ["PFU", "HHKB"],
    "Nintendo": ["Nintendo", "任天堂", "ニンテンドー"],
    "Microsoft": ["Microsoft", "マイクロソフト"],
    "YONEX": ["YONEX", "ヨネックス"],
    "Wilson": ["Wilson", "ウィルソン"],
    "Callaway": ["Callaway", "キャロウェイ"],
    "TaylorMade": ["TaylorMade", "テーラーメイド"],
    "BURTON": ["BURTON", "バートン", "burton"],
    "SALOMON": ["SALOMON", "サロモン"],
    "FLUX": ["FLUX", "フラックス"],
    "snow peak": ["snow peak", "スノーピーク", "スノピ"],
    "Coleman": ["Coleman", "コールマン"],
    "mont-bell": ["mont-bell", "モンベル"],
    "Iwatani": ["Iwatani", "イワタニ"],
    "SOTO": ["SOTO", "ソト"],
    "IKEA": ["IKEA", "イケア"],
    "NITORI": ["ニトリ", "NITORI"],
    "OKAMURA": ["オカムラ", "okamura"],
    "Herman Miller": ["Herman Miller", "ハーマンミラー"],
    "IRIS OHYAMA": ["アイリスオーヤマ", "IRIS OHYAMA"],
    "Kao": ["花王", "Kao"],
    "P&G": ["P&G"],
    "Lion": ["ライオン", "LION"],
    "Elleair": ["エリエール"],
    "Nepia": ["ネピア"],
    "Imabari": ["今治タオル", "今治"],
}


@dataclass(frozen=True)
class ProductType:
    """商品種類（評価用の正解ラベル）と、その商品名・説明文のテンプレート."""

    key: str
    category: str
    group: str
    price: tuple[int, int]
    models: list[tuple[str | None, list[str]]]  # (canonical brand or None, model aliases)
    words: list[str]  # 商品種類を表す語の表記揺れ
    specs: list[str]
    names: list[str]  # {brand} {model} {word} {spec}
    desc: list[str]  # 種類固有の説明文（{model} {spec} {word} を含んでよい）


PHONES: list[tuple[str | None, list[str]]] = [
    ("Apple", ["iPhone 13", "iphone13", "アイフォン13", "iPhone13"]),
    ("Apple", ["iPhone 14 Pro", "iphone14pro", "アイフォン14プロ"]),
    ("Apple", ["iPhone SE 第3世代", "iPhone SE3", "アイフォンSE"]),
    ("Google", ["Pixel 7", "pixel7", "ピクセル7"]),
    ("Google", ["Pixel 8a", "ピクセル8a"]),
    ("Samsung", ["Galaxy S22", "ギャラクシーS22", "galaxy s22"]),
    ("Sony", ["Xperia 5 IV", "エクスペリア5 IV", "xperia5iv"]),
    ("Sharp", ["AQUOS sense7", "アクオスセンス7"]),
]
PHONE_NAMES = [aliases[0] for _, aliases in PHONES] + ["iPhone 15", "アイフォン", "Android"]
CONSOLES = ["Nintendo Switch", "Switch", "スイッチ", "PS5", "プレステ5", "PlayStation 5", "PS4"]

TYPES: list[ProductType] = [
    # ---- ファッション ----
    ProductType(
        "sneakers", "ファッション", "shoes", (2500, 18000),
        [("Nike", ["エアフォース1", "Air Force 1", "エアマックス90"]),
         ("adidas", ["スタンスミス", "Stan Smith", "スーパースター"]),
         ("New Balance", ["996", "574", "CM996"]), (None, ["キャンバス", "ローカット"])],
        ["スニーカー", "シューズ", "靴", "スニーカー 靴"],
        ["26cm", "26.5cm", "27cm", "24.5cm", "ホワイト", "ブラック", "28.0cm"],
        ["{brand} {model} {word} {spec}", "{model} {spec} {word}", "{brand} {word} {spec}",
         "【{brand}】{model} {spec}"],
        ["普段履きに使っていました。", "ソールの減りは少なめです。", "サイズは{spec}です。",
         "白スニーカーで合わせやすいです。", "箱はありません。靴紐は替えてあります。",
         "数回のみ着用。中敷きもきれいです。"],
    ),
    ProductType(
        "leather_shoes", "ファッション", "shoes", (3000, 25000),
        [("REGAL", ["ストレートチップ", "ローファー", "プレーントゥ"]),
         (None, ["ビジネスシューズ", "本革ローファー", "ウイングチップ"])],
        ["革靴", "ビジネスシューズ", "レザーシューズ", "紳士靴"],
        ["25.5cm", "26cm", "26.5cm", "27cm", "ブラック", "ダークブラウン"],
        ["{brand} {model} {spec}", "{word} {model} {spec}", "{brand} {word} {spec} 本革"],
        ["本革のビジネスシューズです。", "就活・仕事用に履いていました。", "かかとの減りが少しあります。",
         "シューキーパー付きで保管していました。", "冠婚葬祭にも使えます。"],
    ),
    ProductType(
        "down_jacket", "ファッション", "outer", (4000, 60000),
        [("THE NORTH FACE", ["ヌプシ", "バルトロライト", "Nuptse"]),
         ("MONCLER", ["マヤ", "Maya"]), ("UNIQLO", ["ウルトラライトダウン", "シームレスダウン"])],
        ["ダウンジャケット", "ダウン", "アウター", "ダウンコート"],
        ["Mサイズ", "Lサイズ", "S", "XL", "ブラック", "ネイビー"],
        ["{brand} {model} {word} {spec}", "{model} {word} {spec}", "{brand} {word} {spec}"],
        ["真冬でも暖かいダウンです。", "フード収納可能。", "クリーニング済みです。",
         "袖口に少し擦れがあります。", "軽くて持ち運びやすいアウターです。"],
    ),
    ProductType(
        "tshirt", "ファッション", "tops", (500, 6000),
        [("UNIQLO", ["U クルーネックT", "エアリズムT"]), ("Champion", ["リバースウィーブ", "ロゴT"]),
         (None, ["無地T", "バンドT", "古着T"])],
        ["Tシャツ", "半袖", "カットソー", "ティーシャツ"],
        ["M", "L", "XL", "ホワイト", "ブラック", "グレー"],
        ["{brand} {model} {word} {spec}", "{word} {spec} {model}", "{brand} {word}"],
        ["綿100%のTシャツです。", "首元のヨレはありません。", "部屋着にどうぞ。",
         "洗濯済みです。", "夏に数回着ました。"],
    ),
    ProductType(
        "handbag", "ファッション", "bag", (1500, 40000),
        [("COACH", ["シグネチャー", "トートバッグ"]), ("Longchamp", ["ル・プリアージュ", "プリアージュ"]),
         (None, ["キャンバストート", "レザーバッグ"])],
        ["バッグ", "ハンドバッグ", "トートバッグ", "ショルダーバッグ"],
        ["A4対応", "ブラック", "ベージュ", "Mサイズ"],
        ["{brand} {model} {word} {spec}", "{brand} {word} {spec}", "{model} {word}"],
        ["通勤用に使っていました。", "A4ファイルが入ります。", "持ち手に使用感があります。",
         "内ポケットあり。", "肩掛けもできます。"],
    ),
    # ---- 家電 ----
    ProductType(
        "vacuum", "家電", "cleaning", (3000, 45000),
        [("Dyson", ["V8", "V10 Fluffy", "V12 Detect Slim"]), ("Makita", ["CL107FD", "充電式クリーナー"]),
         ("Panasonic", ["パワーコードレス", "MC-SB53K"])],
        ["掃除機", "コードレス掃除機", "スティッククリーナー", "クリーナー"],
        ["コードレス", "サイクロン式", "紙パック式", "充電式"],
        ["{brand} {model} {word}", "{brand} {word} {spec}", "{model} {spec} {word}"],
        ["吸引力は問題ありません。", "バッテリーはまだ持ちます。", "付属のノズルもお付けします。",
         "フィルターは洗浄済み。", "充電ドック付きです。"],
    ),
    ProductType(
        "rice_cooker", "家電", "kitchen", (2500, 30000),
        [("ZOJIRUSHI", ["極め炊き", "NW-JX10"]), ("TIGER", ["炊きたて", "JPW-A100"]),
         ("Panasonic", ["おどり炊き", "SR-MPA101"])],
        ["炊飯器", "炊飯ジャー", "IH炊飯器"],
        ["5.5合", "3合", "一升炊き", "IH"],
        ["{brand} {model} {word} {spec}", "{word} {spec} {brand}", "{brand} {spec} {word}"],
        ["毎日ご飯を炊いていました。", "内釜のコーティング剥げはありません。", "しゃもじ・計量カップ付き。",
         "一人暮らし用にちょうどいいサイズです。", "保温機能も問題なく使えます。"],
    ),
    ProductType(
        "microwave", "家電", "kitchen", (3000, 35000),
        [("Panasonic", ["ビストロ", "エレック"]), ("Sharp", ["ヘルシオ", "RE-F18A"]),
         ("IRIS OHYAMA", ["単機能レンジ", "IMB-T178"])],
        ["電子レンジ", "オーブンレンジ", "レンジ"],
        ["フラット庫内", "18L", "26L", "50Hz/60Hz"],
        ["{brand} {model} {word} {spec}", "{word} {spec}", "{brand} {word}"],
        ["温め機能のみ使用していました。", "庫内はきれいに掃除してあります。", "ターンテーブルなしで掃除が楽です。",
         "引っ越しのため出品します。", "トースト機能もあります。"],
    ),
    ProductType(
        "hair_dryer", "家電", "beauty", (1500, 30000),
        [("Dyson", ["Supersonic", "スーパーソニック"]), ("Panasonic", ["ナノケア", "EH-NA0J"]),
         (None, ["ヘアドライヤー"])],
        ["ドライヤー", "ヘアドライヤー"],
        ["大風量", "速乾", "マイナスイオン"],
        ["{brand} {model} {word}", "{brand} {word} {spec}", "{model} {word} {spec}"],
        ["風量が強くすぐ乾きます。", "髪がまとまりやすくなります。", "コードに傷はありません。",
         "折りたたみ式で旅行にも使えます。", "ノズル付き。"],
    ),
    ProductType(
        "headphones", "家電", "audio", (2000, 40000),
        [("Sony", ["WH-1000XM4", "WF-1000XM4"]), ("Bose", ["QuietComfort 45", "QC Earbuds"]),
         ("Apple", ["AirPods Pro", "エアポッズプロ", "AirPods 第3世代"]), ("Anker", ["Soundcore Liberty 4"])],
        ["ワイヤレスイヤホン", "ヘッドホン", "イヤホン", "Bluetoothイヤホン"],
        ["ノイズキャンセリング", "Bluetooth", "ワイヤレス", "ブラック"],
        ["{brand} {model} {word}", "{model} {spec} {word}", "{brand} {word} {spec}"],
        ["ノイズキャンセリングがよく効きます。", "イヤーピースは未使用のものに交換済み。",
         "充電ケース付き。", "Bluetooth接続は問題ありません。", "音質に問題はありません。"],
    ),
    # ---- スマートフォン ----
    ProductType(
        "smartphone", "スマートフォン", "smartphone", (12000, 98000),
        PHONES,
        ["スマホ", "スマートフォン", "本体", "SIMフリー"],
        ["128GB", "256GB", "64GB", "SIMフリー", "ブラック", "ホワイト", "バッテリー89%"],
        ["{model} {spec} {word}", "{brand} {model} {spec}", "{word} {model} {spec} 本体",
         "【美品】{model} {spec}"],
        ["SIMロック解除済みです。", "バッテリー最大容量は{spec}程度です。", "画面割れはありません。",
         "本体のみの出品です。", "初期化済み、ネットワーク利用制限〇です。", "カメラも正常に動作します。"],
    ),
    ProductType(
        "phone_case", "スマートフォン", "smartphone", (300, 4000),
        [("Spigen", PHONE_NAMES), ("ELECOM", PHONE_NAMES), (None, PHONE_NAMES)],
        ["ケース", "スマホケース", "手帳型ケース", "カバー"],
        ["クリア", "手帳型", "耐衝撃", "MagSafe対応"],
        ["{model} 対応 {word} {spec}", "{brand} {model}用 {word}", "{spec} {word} {model}"],
        ["{model}用のケースです。本体は付属しません。", "耐衝撃タイプです。", "カード収納付きの手帳型です。",
         "装着して数日のみ使用。", "黄ばみはほとんどありません。"],
    ),
    ProductType(
        "screen_protector", "スマートフォン", "smartphone", (200, 2000),
        [("ELECOM", PHONE_NAMES), ("Spigen", PHONE_NAMES), (None, PHONE_NAMES)],
        ["保護フィルム", "ガラスフィルム", "液晶保護フィルム"],
        ["2枚入り", "ブルーライトカット", "強化ガラス", "未開封"],
        ["{model} {word} {spec}", "{brand} {model}用 {word}", "{word} {spec} {model}対応"],
        ["{model}対応のガラスフィルムです。", "未開封品です。", "貼り付けガイド付き。",
         "サイズ違いで購入したため出品します。", "指紋がつきにくいタイプ。"],
    ),
    ProductType(
        "charger", "スマートフォン", "smartphone", (500, 6000),
        [("Anker", ["PowerCore 10000", "Nano II 30W", "PowerPort"]), ("Apple", ["20W USB-C電源アダプタ"]),
         ("ELECOM", ["急速充電器", "Lightningケーブル"])],
        ["充電器", "モバイルバッテリー", "充電ケーブル", "ACアダプタ"],
        ["USB-C", "PD対応", "急速充電", "10000mAh", "1m"],
        ["{brand} {model} {word} {spec}", "{word} {spec} {brand}", "{model} {spec}"],
        ["iPhone・Androidどちらにも使えます。", "PD対応で急速充電できます。",
         "旅行用に購入しましたが使用回数は少ないです。", "ケーブルは付属しません。", "動作確認済みです。"],
    ),
    # ---- PC・周辺機器 ----
    ProductType(
        "laptop", "PC・周辺機器", "pc", (20000, 160000),
        [("Apple", ["MacBook Air M1", "macbook air m2", "マックブックエア"]),
         ("Lenovo", ["ThinkPad X1 Carbon", "IdeaPad Slim 5"]), ("Dell", ["XPS 13", "Inspiron 14"])],
        ["ノートパソコン", "ノートPC", "パソコン", "ラップトップ"],
        ["8GB/256GB", "16GB/512GB", "Core i5", "13インチ", "Windows11"],
        ["{brand} {model} {spec} {word}", "{model} {spec}", "{word} {brand} {model} {spec}"],
        ["初期化済みです。", "バッテリー充放電回数は少なめ。", "キーボードのテカリが少しあります。",
         "充電器付属。", "大学のレポート作成に使っていました。", "Officeは付属しません。"],
    ),
    ProductType(
        "monitor", "PC・周辺機器", "pc", (5000, 50000),
        [("Dell", ["S2721DS", "U2723QE"]), ("LG", ["27UL500", "UltraGear"]),
         ("IRIS OHYAMA", ["ILD-A23FHD"])],
        ["モニター", "ディスプレイ", "PCモニター", "液晶モニター"],
        ["27インチ", "24インチ", "4K", "IPS", "フルHD"],
        ["{brand} {model} {spec} {word}", "{spec} {word} {brand}", "{word} {spec} {model}"],
        ["ドット抜けはありません。", "HDMIケーブル付き。", "在宅勤務用に使用していました。",
         "スタンドの高さ調整ができます。", "画面に傷はありません。"],
    ),
    ProductType(
        "keyboard", "PC・周辺機器", "pc", (1500, 30000),
        [("Logicool", ["MX Keys", "K380", "G913"]), ("PFU", ["Happy Hacking Keyboard", "HHKB Professional"]),
         ("ELECOM", ["TK-FDM110"])],
        ["キーボード", "ワイヤレスキーボード", "メカニカルキーボード"],
        ["日本語配列", "英語配列", "Bluetooth", "テンキーレス"],
        ["{brand} {model} {word} {spec}", "{model} {spec}", "{word} {spec} {brand}"],
        ["打鍵感がよく気に入っていました。", "キーのテカリはありません。", "Bluetoothで3台まで切り替え可能。",
         "USBレシーバー付き。", "日本語配列です。"],
    ),
    ProductType(
        "mouse", "PC・周辺機器", "pc", (800, 15000),
        [("Logicool", ["MX Master 3", "M650", "G Pro X Superlight"]), ("ELECOM", ["M-XGM10", "静音マウス"]),
         ("Microsoft", ["Bluetooth Mouse", "Arc Mouse"])],
        ["マウス", "ワイヤレスマウス", "ゲーミングマウス"],
        ["静音", "Bluetooth", "無線", "ブラック"],
        ["{brand} {model} {word}", "{model} {spec} {word}", "{word} {spec} {brand}"],
        ["クリック音が静かなマウスです。", "ホイールの動作も問題ありません。", "電池式です。",
         "手にフィットする形状です。", "USBレシーバー付き。"],
    ),
    ProductType(
        "tablet", "PC・周辺機器", "pc", (12000, 90000),
        [("Apple", ["iPad 第9世代", "iPad Air 第5世代", "アイパッド", "iPad mini 6"]),
         ("Samsung", ["Galaxy Tab S8", "ギャラクシータブ"]), ("Lenovo", ["Tab P11"])],
        ["タブレット", "タブレット端末"],
        ["Wi-Fiモデル", "64GB", "256GB", "10.9インチ"],
        ["{model} {spec} {word}", "{brand} {model} {spec}", "{word} {model} {spec}"],
        ["動画視聴用に使っていました。", "画面に目立つ傷はありません。", "Wi-Fiモデルです。",
         "Apple Pencil対応。", "初期化済み。"],
    ),
    # ---- スポーツ用品 ----
    ProductType(
        "running_shoes", "スポーツ用品", "shoes", (2500, 20000),
        [("ASICS", ["GEL-KAYANO", "ゲルカヤノ", "ノヴァブラスト"]), ("Nike", ["ペガサス", "ヴェイパーフライ"]),
         ("adidas", ["アディゼロ", "adizero"])],
        ["ランニングシューズ", "ランシュー", "ジョギングシューズ"],
        ["26cm", "27cm", "25.5cm", "ワイド"],
        ["{brand} {model} {word} {spec}", "{model} {spec}", "{word} {brand} {spec}"],
        ["マラソン練習で100kmほど走りました。", "クッション性が高いです。", "ソールはまだ十分残っています。",
         "サイズが合わず出品します。", "通気性のよいアッパーです。"],
    ),
    ProductType(
        "yoga_mat", "スポーツ用品", "fitness", (800, 6000),
        [(None, ["ヨガマット", "トレーニングマット"]), ("IRIS OHYAMA", ["エクササイズマット"])],
        ["ヨガマット", "ストレッチマット", "マット"],
        ["10mm", "6mm", "厚手", "収納ケース付き"],
        ["{model} {spec}", "{brand} {word} {spec}", "{word} {spec} 宅トレ"],
        ["宅トレ用に使っていました。", "厚手で膝が痛くなりません。", "滑りにくい素材です。",
         "収納バンド付き。", "ピラティスにも使えます。"],
    ),
    ProductType(
        "dumbbell", "スポーツ用品", "fitness", (1500, 15000),
        [(None, ["可変式ダンベル", "ダンベル", "鉄アレイ"]), ("IRIS OHYAMA", ["ダンベルセット"])],
        ["ダンベル", "ダンベルセット", "筋トレ器具"],
        ["10kg×2", "20kg", "5kg", "可変式"],
        ["{model} {spec}", "{word} {spec}", "{brand} {word} {spec}"],
        ["自宅で筋トレに使用していました。", "重さを調整できます。", "プレートに錆はありません。",
         "重いので発送は大型便になります。", "ラバーコーティングで床を傷つけにくいです。"],
    ),
    ProductType(
        "tennis_racket", "スポーツ用品", "racket", (2000, 25000),
        [("YONEX", ["EZONE 100", "VCORE 98", "イーゾーン"]), ("Wilson", ["Blade 98", "Clash 100", "ブレード"])],
        ["テニスラケット", "硬式テニスラケット", "ラケット"],
        ["G2", "G3", "300g", "ガット張り済み"],
        ["{brand} {model} {word} {spec}", "{model} {spec}", "{word} {brand} {model}"],
        ["グリップテープは新品に交換済み。", "フレームに小傷があります。", "ガットは張りたてです。",
         "部活で使っていました。", "ケース付き。"],
    ),
    ProductType(
        "golf_club", "スポーツ用品", "golf", (3000, 50000),
        [("Callaway", ["PARADYM", "ROGUE ST", "パラダイム"]), ("TaylorMade", ["SIM2", "ステルス", "Qi10"])],
        ["ドライバー", "アイアンセット", "ゴルフクラブ", "フェアウェイウッド"],
        ["10.5度", "S", "SR", "5-PW", "ヘッドカバー付き"],
        ["{brand} {model} {word} {spec}", "{model} {word} {spec}", "{word} {brand} {spec}"],
        ["ラウンドで数回使用しました。", "フェースに打痕が少しあります。", "ヘッドカバー付き。",
         "シャフトの硬さは{spec}です。", "練習場メインで使っていました。"],
    ),
    # ---- アウトドア用品 ----
    ProductType(
        "snowboard", "アウトドア用品", "snow", (8000, 60000),
        [("BURTON", ["Custom", "カスタム", "Process"]), ("SALOMON", ["Huck Knife", "ハックナイフ"]),
         (None, ["グラトリ板", "キャンバー板"])],
        ["スノーボード", "スノボ", "スノーボード 板", "ボード"],
        ["152cm", "155cm", "148cm", "158cm", "キャンバー", "ロッカー"],
        ["{brand} {model} {word} {spec}", "{word} {model} {spec}", "{brand} {spec} {word}",
         "{model} {spec} スノボ板"],
        ["板のみの出品です。", "ソールにワックス済み。", "エッジの錆はありません。",
         "グラトリ向けのやわらかめの板です。", "2シーズン使用しました。", "長さは{spec}です。"],
    ),
    ProductType(
        "snowboard_binding", "アウトドア用品", "snow", (3000, 30000),
        [("BURTON", ["Cartel", "カーテル", "Step On"]), ("FLUX", ["DS", "XF"]), ("SALOMON", ["Hologram"])],
        ["ビンディング", "バインディング", "スノーボード ビンディング"],
        ["Mサイズ", "Lサイズ", "S/M", "M/L"],
        ["{brand} {model} {word} {spec}", "{word} {model} {spec}", "スノボ {word} {brand} {spec}"],
        ["スノーボード用のビンディングです。板は付属しません。", "ストラップの破損はありません。",
         "ビス付き。", "ハイバックに擦れがあります。", "1シーズン使用。"],
    ),
    ProductType(
        "snowboard_boots", "アウトドア用品", "snow", (3000, 30000),
        [("BURTON", ["Moto", "Ruler", "ルーラー"]), ("SALOMON", ["Launch", "ローンチ"]), (None, ["BOAブーツ"])],
        ["スノーボードブーツ", "スノボブーツ", "ブーツ"],
        ["26cm", "27cm", "25cm", "BOA"],
        ["{brand} {model} {word} {spec}", "{word} {spec} {brand}", "{model} {word} {spec}"],
        ["スノーボード用のブーツです。", "インナーの潰れは少なめ。", "BOAで簡単に締められます。",
         "サイズは{spec}です。", "数回滑っただけです。"],
    ),
    ProductType(
        "tent", "アウトドア用品", "camp", (5000, 80000),
        [("snow peak", ["アメニティドーム", "ランドロック"]), ("Coleman", ["タフドーム", "ツーリングドーム"]),
         ("mont-bell", ["ムーンライト", "ステラリッジ"])],
        ["テント", "ドームテント", "キャンプテント"],
        ["4人用", "2人用", "ソロ", "前室あり"],
        ["{brand} {model} {word} {spec}", "{model} {spec}", "{word} {spec} {brand}"],
        ["キャンプで3回使用しました。", "ポール・ペグ付属。", "撥水加工が残っています。",
         "設営が簡単なテントです。", "汚れは拭き取り済み。"],
    ),
    ProductType(
        "sleeping_bag", "アウトドア用品", "camp", (2000, 30000),
        [("mont-bell", ["ダウンハガー", "シームレスバロウバッグ"]), ("Coleman", ["パフォーマー", "封筒型シュラフ"]),
         ("snow peak", ["セパレートオフトン"])],
        ["寝袋", "シュラフ", "スリーピングバッグ"],
        ["#3", "マミー型", "封筒型", "快適温度5℃"],
        ["{brand} {model} {word} {spec}", "{word} {spec} {brand}", "{model} {spec}"],
        ["冬キャンプでも暖かかったです。", "収納袋付き。", "洗濯済みです。",
         "コンパクトに収納できます。", "車中泊にも使えます。"],
    ),
    ProductType(
        "camp_stove", "アウトドア用品", "camp", (1500, 15000),
        [("Iwatani", ["タフまる", "ジュニアコンパクトバーナー"]), ("SOTO", ["ST-310", "レギュレーターストーブ"]),
         ("snow peak", ["ギガパワーストーブ"])],
        ["バーナー", "シングルバーナー", "カセットコンロ", "ストーブ"],
        ["CB缶", "OD缶", "ケース付き", "風防付き"],
        ["{brand} {model} {word} {spec}", "{model} {spec}", "{word} {spec} {brand}"],
        ["キャンプ飯に使っていました。", "点火も問題ありません。", "ガス缶は付属しません。",
         "収納ケース付き。", "ソロキャンプにちょうどいいサイズ。"],
    ),
    # ---- 本 ----
    ProductType(
        "novel", "本", "book", (300, 2000),
        [(None, ["夜明けの図書室", "風の街の探偵", "七月の約束", "海辺の時計台"])],
        ["小説", "文庫本", "単行本"],
        ["文庫", "単行本", "初版", "帯付き"],
        ["{model} {word} {spec}", "{word} {model}", "【{word}】{model} {spec}"],
        ["一度読んだだけです。", "ミステリー小説です。", "カバーに少し日焼けがあります。",
         "書き込みはありません。", "通勤中に読みました。"],
    ),
    ProductType(
        "manga", "本", "book", (500, 12000),
        [(None, ["銀河少年団", "剣と花の国", "放課後の魔法使い", "深海探偵団"])],
        ["漫画", "コミック", "マンガ", "全巻セット"],
        ["1〜20巻", "全巻セット", "1〜10巻", "既刊全巻"],
        ["{model} {spec} {word}", "{word} {model} {spec}", "{model} {word} 全巻"],
        ["全巻セットでの出品です。", "日焼けが少しあります。", "まとめて読みたい方にどうぞ。",
         "カバー付き。", "漫画喫茶落ちではありません。"],
    ),
    ProductType(
        "textbook", "本", "book", (500, 4000),
        [(None, ["TOEIC 公式問題集", "基本情報技術者 過去問", "大学入試 英単語", "簿記2級 テキスト",
                 "線形代数入門"])],
        ["参考書", "問題集", "テキスト", "教科書"],
        ["2025年版", "最新版", "書き込みなし", "赤シート付き"],
        ["{model} {spec}", "{model} {word} {spec}", "{word} {model}"],
        ["資格試験の勉強に使いました。", "書き込みはありません。", "付属のCD・赤シート付き。",
         "数ページにマーカーがあります。", "大学の授業で使用しました。"],
    ),
    ProductType(
        "cookbook", "本", "book", (300, 2000),
        [(None, ["毎日のおかず200品", "はじめての作り置き", "パン作りの基本", "スパイスカレーの本"])],
        ["料理本", "レシピ本", "実用書"],
        ["ムック", "美品", "帯付き"],
        ["{model} {word}", "{word} {model} {spec}", "{model} {spec}"],
        ["料理初心者にもわかりやすいレシピ本です。", "数回参考にしただけです。", "汚れはほとんどありません。",
         "写真が多く見やすいです。", "キッチンに置いていたため少し汚れがあります。"],
    ),
    # ---- ゲーム ----
    ProductType(
        "game_console", "ゲーム", "game", (10000, 60000),
        [("Nintendo", ["Nintendo Switch 有機ELモデル", "Switch Lite", "スイッチ 本体", "ニンテンドースイッチ"]),
         ("Sony", ["PS5", "PlayStation 5", "プレステ5", "PS4 Pro"])],
        ["ゲーム機", "本体", "ゲーム機本体"],
        ["本体", "箱付き", "ディスクドライブ搭載", "ネオン", "ホワイト"],
        ["{brand} {model} {spec}", "{model} {word} {spec}", "{model} 本体 {spec}"],
        ["本体一式の出品です。", "コントローラー1個付き。", "動作確認済み、初期化済みです。",
         "箱・説明書あります。", "ソフトは付属しません。"],
    ),
    ProductType(
        "game_soft", "ゲーム", "game", (800, 7000),
        [(None, ["星降る迷宮RPG", "レーシングスターズ", "ドリームアイランド", "モンスター狩猟記",
                 "パズルの森"])],
        ["ソフト", "ゲームソフト", "パッケージ版"],
        CONSOLES,
        ["{spec} ソフト {model}", "{model} {spec} {word}", "{word} {model} {spec}用"],
        ["{spec}用ソフトです。本体は付属しません。", "パッケージ版です。", "ディスクに傷はありません。",
         "クリア済みのため出品します。", "特典コードは使用済みです。"],
    ),
    ProductType(
        "controller", "ゲーム", "game", (1500, 12000),
        [("Nintendo", ["Switch Proコントローラー", "スイッチ プロコン", "Switch ジョイコン", "Joy-Con"]),
         ("Sony", ["PS5 DualSense", "デュアルセンス", "PS4 DUALSHOCK 4"]),
         ("Microsoft", ["Xbox ワイヤレスコントローラー"])],
        ["コントローラー", "コントローラ", "ゲームパッド"],
        ["ホワイト", "ブラック", "ネオン", "純正"],
        ["{model} {word} {spec}", "{brand} {model} {spec}", "{model} {spec} {word}"],
        ["純正のコントローラーです。", "スティックのドリフトはありません。", "充電ケーブル付き。",
         "ボタンの反応も問題ありません。", "本体は付属しません。"],
    ),
    # ---- 家具 ----
    ProductType(
        "sofa", "家具", "living", (3000, 60000),
        [("IKEA", ["KIVIK", "クリッパン"]), ("NITORI", ["Nポケット", "ソファベッド"]), (None, ["ローソファ"])],
        ["ソファ", "ソファー", "2人掛けソファ", "カウチ"],
        ["2人掛け", "3人掛け", "ファブリック", "グレー"],
        ["{brand} {model} {word} {spec}", "{word} {spec} {brand}", "{model} {spec}"],
        ["引っ越しのため出品します。", "座面のへたりは少なめです。", "カバーは洗濯できます。",
         "引き取りに来られる方歓迎。", "ペットのいない環境で使用。"],
    ),
    ProductType(
        "desk", "家具", "study", (2000, 40000),
        [("IKEA", ["MICKE", "LAGKAPTEN"]), ("NITORI", ["パソコンデスク", "ワークデスク"]),
         (None, ["昇降デスク", "電動昇降デスク"])],
        ["デスク", "机", "パソコンデスク", "学習机"],
        ["幅120cm", "幅100cm", "電動昇降", "ホワイト"],
        ["{brand} {model} {word} {spec}", "{model} {spec}", "{word} {spec} {brand}"],
        ["在宅勤務用に使っていました。", "天板に小傷があります。", "組み立て済みです。",
         "モニターを2台置けます。", "高さ調整できます。"],
    ),
    ProductType(
        "office_chair", "家具", "study", (3000, 90000),
        [("OKAMURA", ["シルフィー", "コンテッサ"]), ("Herman Miller", ["アーロンチェア", "セイルチェア"]),
         ("NITORI", ["ワークチェア"])],
        ["オフィスチェア", "ワークチェア", "デスクチェア", "椅子"],
        ["ランバーサポート", "メッシュ", "肘掛け付き", "Bサイズ"],
        ["{brand} {model} {word} {spec}", "{model} {spec}", "{word} {spec} {brand}"],
        ["長時間座っても疲れにくい椅子です。", "キャスターの動きは問題ありません。",
         "座面に少し擦れがあります。", "リクライニング可能です。", "在宅勤務で使用しました。"],
    ),
    ProductType(
        "bookshelf", "家具", "storage", (1500, 25000),
        [("IKEA", ["BILLY", "KALLAX", "カラックス"]), ("NITORI", ["カラーボックス", "Nクリック"]),
         (None, ["スチールラック", "オープンラック"])],
        ["本棚", "ラック", "シェルフ", "書棚"],
        ["5段", "3段", "幅80cm", "ホワイト"],
        ["{brand} {model} {word} {spec}", "{word} {spec} {brand}", "{model} {spec}"],
        ["漫画や文庫本がたくさん入ります。", "棚板の高さを調整できます。", "組み立て済みのため大型配送です。",
         "多少の擦れがあります。", "壁に固定していました。"],
    ),
    ProductType(
        "bed", "家具", "living", (3000, 50000),
        [("NITORI", ["Nスリープ", "ポケットコイルマットレス"]), ("IKEA", ["MALM", "マルム"]),
         (None, ["すのこベッド", "ロフトベッド"])],
        ["ベッド", "マットレス", "ベッドフレーム"],
        ["シングル", "セミダブル", "ダブル", "収納付き"],
        ["{brand} {model} {word} {spec}", "{word} {spec} {brand}", "{model} {spec}"],
        ["シングルサイズです。", "マットレスにシミはありません。", "分解して発送します。",
         "引き取り限定です。", "寝心地のよいマットレスです。"],
    ),
    # ---- 日用品 ----
    ProductType(
        "detergent", "日用品", "laundry", (300, 3000),
        [("Kao", ["アタック", "アタックZERO"]), ("P&G", ["アリエール", "ボールド", "ジェルボール"]),
         ("Lion", ["トップ", "ナノックス"])],
        ["洗濯洗剤", "洗剤", "詰め替え", "液体洗剤"],
        ["詰め替え用", "3個セット", "超特大", "未開封"],
        ["{brand} {model} {word} {spec}", "{model} {spec}", "{word} {model} {spec}"],
        ["未開封品です。", "まとめ買いしたものの余りです。", "詰め替え用です。",
         "部屋干しでも臭いにくいタイプ。", "賞味期限はありません。"],
    ),
    ProductType(
        "tissue", "日用品", "paper", (300, 2500),
        [("Elleair", ["ティッシュ", "トイレットペーパー"]), ("Nepia", ["鼻セレブ", "ティッシュペーパー"]),
         (None, ["ボックスティッシュ"])],
        ["ティッシュ", "ティッシュペーパー", "トイレットペーパー", "日用品"],
        ["5箱セット", "12ロール", "まとめ売り", "未開封"],
        ["{brand} {model} {spec}", "{model} {spec} {word}", "{word} {spec}"],
        ["未開封です。", "まとめ売りです。", "保管中の箱潰れがあります。",
         "柔らかい肌触りのティッシュです。", "ストックの整理のため出品します。"],
    ),
    ProductType(
        "toothbrush", "日用品", "sanitary", (200, 3000),
        [("Lion", ["クリニカ", "システマ"]), ("Kao", ["クリアクリーン", "ディープクリーン"]),
         (None, ["歯ブラシ", "歯磨き粉"])],
        ["歯ブラシ", "歯磨き粉", "ハミガキ", "オーラルケア"],
        ["10本セット", "ふつう", "やわらかめ", "未開封"],
        ["{brand} {model} {word} {spec}", "{model} {spec}", "{word} {spec} {brand}"],
        ["未開封の歯ブラシセットです。", "まとめ買いの余りです。", "フッ素配合の歯磨き粉です。",
         "旅行用にも便利です。", "家族用に購入したものです。"],
    ),
    ProductType(
        "storage_box", "日用品", "storage", (500, 6000),
        [("IRIS OHYAMA", ["収納ケース", "チェスト"]), ("NITORI", ["Nインボックス", "インボックス"]),
         (None, ["衣装ケース", "プラスチック収納"])],
        ["収納ボックス", "収納ケース", "衣装ケース", "整理ボックス"],
        ["3段", "引き出し式", "ホワイト", "4個セット"],
        ["{brand} {model} {spec}", "{word} {spec} {brand}", "{model} {word} {spec}"],
        ["衣替えの収納に便利です。", "多少の擦れがあります。", "カラーボックスにぴったり入ります。",
         "スタッキングできます。", "引っ越しで不要になりました。"],
    ),
    ProductType(
        "towel", "日用品", "sanitary", (300, 4000),
        [("Imabari", ["バスタオル", "フェイスタオル"]), ("UNIQLO", ["ハンドタオル"]), (None, ["タオルセット"])],
        ["タオル", "バスタオル", "フェイスタオル", "タオルセット"],
        ["2枚セット", "5枚セット", "新品", "ホワイト"],
        ["{brand} {model} {spec}", "{word} {spec} {brand}", "{model} {word} {spec}"],
        ["吸水性のよいタオルです。", "新品未使用です。", "いただきものです。",
         "ふわふわの肌触り。", "ギフト箱はありません。"],
    ),
]

# 種類によらない説明文（フリマの定型文。カテゴリをまたいだノイズとして混ぜる）
FILLER = [
    "即購入OKです。", "ご不明点はコメントください。", "値下げ交渉に応じます。", "喫煙者・ペットはいません。",
    "自宅保管品のためご理解ある方のみお願いします。", "匿名配送で発送します。", "梱包はしっかり行います。",
    "まとめ買いで割引します。", "神経質な方はご遠慮ください。", "プロフィールをご覧ください。",
    "早い者勝ちです。", "土日に発送します。",
]
CONDITION_TEXT = {
    "new": ["新品・未使用です。", "購入後未開封のまま保管していました。"],
    "like_new": ["未使用に近い状態です。", "数回使用しただけでとてもきれいです。"],
    "good": ["目立った傷や汚れはありません。", "使用感は少なめです。"],
    "fair": ["やや傷や汚れがあります。", "使用に伴う小傷があります。"],
    "poor": ["傷や汚れがあります。", "使用感がかなりあります。"],
    "very_poor": ["全体的に状態が悪いです。ジャンク扱いでお願いします。", "動作未確認のジャンク品です。"],
}


# 用途の近い別種類への言及（例: スノーボード板の説明文に「ビンディングは付属しません」）。
# 本体とアクセサリーの区別を難しくするための意図的なノイズ
CROSS_REF = ["{other}は付属しません。", "{other}と一緒に使っていました。", "{other}も別で出品しています。",
             "{other}とのセットではありません。"]
P_CROSS_REF = 0.25
P_SHORT_NAME = 0.10


def _to_fullwidth(s: str) -> str:
    """ASCII 英数字を全角に変換（NFKC で元に戻る表記揺れ）."""
    return "".join(chr(ord(c) + 0xFEE0) if ("!" <= c <= "~") else c for c in s)


def _vary(name: str, rng: random.Random) -> str:
    """商品名の表記揺れ: 全角化・空白除去・全角空白・大文字化."""
    r = rng.random()
    if r < 0.10:
        name = _to_fullwidth(name)
    elif r < 0.22:
        name = name.replace(" ", "")
    elif r < 0.30:
        name = name.replace(" ", "　")
    elif r < 0.36:
        name = name.upper()
    return name


def _fill(template: str, rng: random.Random, fields: dict[str, str]) -> str:
    out = template
    for k, v in fields.items():
        out = out.replace("{" + k + "}", v)
    return " ".join(out.split())


def _make_item(t: ProductType, rng: random.Random, idx: int,
               base: dt.datetime) -> tuple[dict, dict]:
    brand_canon, model_aliases = rng.choice(t.models)
    model = rng.choice(model_aliases)
    brand_alias = rng.choice(BRAND_ALIASES[brand_canon]) if brand_canon else ""
    fields = {"brand": brand_alias, "model": model, "word": rng.choice(t.words),
              "spec": rng.choice(t.specs)}
    if rng.random() < P_SHORT_NAME:  # 短い商品名（型番のみ・種類名のみ）
        name = _vary(rng.choice([model, fields["word"]]), rng)
    else:
        name = _vary(_fill(rng.choice(t.names), rng, fields), rng)
    condition = rng.choices(CONDITIONS, CONDITION_WEIGHTS)[0]

    r = rng.random()
    if r < 0.03:
        description = ""  # 説明文なし（空入力のケース）
    else:
        n_type = 1 if r < 0.25 else rng.randint(2, 3)
        sents = [_fill(s, rng, fields) for s in rng.sample(t.desc, min(n_type, len(t.desc)))]
        sents.append(rng.choice(CONDITION_TEXT[condition]))
        siblings = [o for o in TYPES if o.group == t.group and o.key != t.key]
        if siblings and rng.random() < P_CROSS_REF:
            other = rng.choice(rng.choice(siblings).words)
            sents.append(rng.choice(CROSS_REF).replace("{other}", other))
        sents.extend(rng.sample(FILLER, rng.randint(0, 3)))
        rng.shuffle(sents)
        description = "\n".join(sents) if rng.random() < 0.5 else "".join(sents)

    lo, hi = t.price
    factor = {"new": 1.0, "like_new": 0.9, "good": 0.75, "fair": 0.6, "poor": 0.45,
              "very_poor": 0.3}[condition]
    price = max(1, int(round(rng.uniform(lo, hi) * factor, -2)) or 100)
    # API 契約に合わせ、brand は 15% を null（空）にする
    brand = brand_canon if (brand_canon and rng.random() >= 0.15) else ""
    created = base + dt.timedelta(minutes=rng.randint(0, 70 * 24 * 60))
    item = {
        "item_id": f"syn-{idx:05d}",
        "name": name,
        "description": description,
        "category": t.category,
        "brand": brand,
        "condition": condition,
        "price": price,
        "status": rng.choices(STATUSES, STATUS_WEIGHTS)[0],
        "created_at": created.strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    label = {"item_id": item["item_id"], "product_type": t.key, "related_group": t.group}
    return item, label


def generate(n_items: int, seed: int) -> tuple[list[dict], list[dict]]:
    """商品（API 相当の列）と正解ラベルを生成する。種類は均等に割り当て、順序は乱数で並べ替える."""
    rng = random.Random(seed)
    base = dt.datetime(2026, 10, 1, 0, 0, 0)
    assigned = [TYPES[i % len(TYPES)] for i in range(n_items)]
    rng.shuffle(assigned)
    items, labels = [], []
    for idx, t in enumerate(assigned):
        item, label = _make_item(t, rng, idx, base)
        items.append(item)
        labels.append(label)
    return items, labels


def write_csv(path: Path, rows: list[dict], fields: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)
