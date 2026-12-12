"""合成データ（MerRec と同じ 25 列のスキーマ）の生成。テスト・EDA 処理の検証専用.

値はすべて乱数による架空のもので、MerRec の実データ・実測値ではない。
"""

from __future__ import annotations

import datetime as dt
import random
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

ARROW_SCHEMA = pa.schema(
    [
        ("user_id", pa.int64()),
        ("stime", pa.timestamp("us")),
        ("session_id", pa.string()),
        ("sequence_id", pa.string()),
        ("sequence_length", pa.int64()),
        ("event_id", pa.string()),
        ("item_id", pa.int64()),
        ("product_id", pa.string()),
        ("name", pa.string()),
        ("price", pa.float64()),
        ("c0_name", pa.string()),
        ("c0_id", pa.int64()),
        ("c1_name", pa.string()),
        ("c1_id", pa.int64()),
        ("c2_name", pa.string()),
        ("c2_id", pa.int64()),
        ("brand_name", pa.string()),
        ("brand_id", pa.int64()),
        ("item_condition_id", pa.int64()),
        ("item_condition_name", pa.string()),
        ("size_name", pa.string()),
        ("size_id", pa.int64()),
        ("color", pa.string()),
        ("shipper_id", pa.int64()),
        ("shipper_name", pa.string()),
    ]
)
CONDITIONS = {1: "New", 2: "Like new", 3: "Good", 4: "Fair", 5: "Poor"}
C0 = [(1, "Women"), (2, "Men"), (3, "Electronics"), (4, "Toys & Collectibles")]
WORDS = ["synthetic", "widget", "gadget", "shirt", "lamp", "toy", "case", "blue", "vintage", "set"]
EVENTS = ["item_view"] * 8 + ["item_like", "item_add_to_cart_tap", "offer_make", "buy_comp"]


def make_event(**over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "user_id": 1,
        "stime": dt.datetime(2023, 5, 10, 12, 0, 0),
        "session_id": "SYN-SESSION-1",
        "sequence_id": "SYN-SEQ-1",
        "sequence_length": 1,
        "event_id": "item_view",
        "item_id": 1,
        "product_id": "SYN-PRODUCT-1",
        "name": "synthetic widget alpha",
        "price": 10.0,
        "c0_name": "Women",
        "c0_id": 1,
        "c1_name": "Tops",
        "c1_id": 11,
        "c2_name": "T-shirts",
        "c2_id": 111,
        "brand_name": "SynBrand",
        "brand_id": 7,
        "item_condition_id": 3,
        "item_condition_name": "Good",
        "size_name": None,
        "size_id": None,
        "color": None,
        "shipper_id": 1,
        "shipper_name": "Buyer",
    }
    row.update(over)
    return row


def write_shard(path: Path, rows: list[dict[str, Any]], schema: pa.Schema = ARROW_SCHEMA) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pylist(rows, schema=schema), path)
    return path


def generate(
    root: Path, months: tuple[str, ...], shards_per_month: int, seed: int, n_items: int = 3000
) -> list[tuple[str, Path]]:
    """月ごとのシャードを生成し (ラベル, パス) を返す。系列は月・シャードをまたぎうる."""
    rng = random.Random(seed)
    month_starts = [dt.datetime(int(m[:4]), int(m[4:6]), 1) for m in months]
    rows_by_shard: dict[tuple[int, int], list[dict[str, Any]]] = {}
    items = {}
    for item_id in range(1, n_items + 1):
        c0_id, c0_name = rng.choice(C0)
        cond = rng.choice([0, 1, 2, 3, 4, 5])
        brand = rng.choice([0, 0, 11, 12, 13, 14, 15])
        title = " ".join(rng.sample(WORDS, rng.randint(1, 4)))
        items[item_id] = make_event(
            item_id=item_id,
            name=title if rng.random() > 0.02 else rng.choice([None, ""]),
            price=float(rng.choice([3, 5, 9, 15, 25, 40, 75, 120, 300, 800])),
            c0_id=c0_id,
            c0_name=c0_name,
            c1_id=c0_id * 10 + rng.randint(0, 2),
            c2_id=None if rng.random() < 0.1 else c0_id * 100 + rng.randint(0, 5),
            brand_id=brand,
            brand_name=None if brand == 0 else f"SynBrand{brand}",
            item_condition_id=cond,
            item_condition_name=CONDITIONS.get(cond),
            size_id=None if rng.random() < 0.6 else rng.randint(1, 5),
            color=None if rng.random() < 0.9 else rng.choice(["Red", "Black"]),
            shipper_id=rng.choice([1, 2]),
            shipper_name=None if rng.random() < 0.01 else "Buyer",
            product_id=f"SYN-PRODUCT-{brand}-{c0_id}",
        )
    n_users = max(10, n_items // 20)
    for user in range(1, n_users + 1):
        for s in range(rng.randint(1, 4)):
            m_idx = rng.randrange(len(months))
            start = month_starts[m_idx] + dt.timedelta(
                days=rng.randint(0, 27), seconds=rng.randint(0, 86399)
            )
            length = rng.randint(2, 12)
            seq_id = f"SYN-SEQ-{s}"  # ユーザー間で共有されうる（User-level unique）
            session = f"SYN-SESSION-{s}"
            for k in range(length):
                if rng.random() < 0.1:
                    continue  # 系列の部分欠落
                t = start + dt.timedelta(minutes=7 * k)
                month_idx = next(
                    (i for i, ms in reversed(list(enumerate(month_starts))) if t >= ms), 0
                )
                item = items[rng.randint(1, n_items)]
                row = dict(item)
                row.update(
                    user_id=100000 + user,
                    stime=t,
                    session_id=session,
                    sequence_id=seq_id,
                    sequence_length=length,
                    event_id=rng.choice(EVENTS),
                )
                if rng.random() < 0.02:
                    row["price"] = row["price"] + 1.0  # 同一商品の価格変化
                shard = rng.randrange(shards_per_month)
                rows_by_shard.setdefault((month_idx, shard), []).append(row)
    out = []
    for m_idx, month in enumerate(months):
        for shard in range(shards_per_month):
            label = f"{month}/{shard:012d}.parquet"
            path = write_shard(root / label, rows_by_shard.get((m_idx, shard), []))
            out.append((label, path))
    return out
