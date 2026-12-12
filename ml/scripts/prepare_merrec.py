"""ML-00-D1: MerRec の取得計画・取得・共通前処理・EDA・リーク検証の CLI.

既定の実行では外部通信・実データ取得を行わない。
  - 外部通信するのは `manifest --fetch-metadata`（Hub のメタデータのみ）と
    `download --execute`（承認ゲート合格時のみ、Parquet 本体）だけ。
  - 前処理系のサブコマンドは `--source synthetic`（既定）で合成データを対象にする。
    `--source real` は取得記録と SHA-256 が manifest と一致するローカルファイルのみを使う。

実行例（リポジトリのルートで、ML 用仮想環境の python を使う）:
  ml/.venv/bin/python ml/scripts/prepare_merrec.py plan
  ml/.venv/bin/python ml/scripts/prepare_merrec.py demo-synthetic

終了コード: 0 正常 / 1 エラー（分類コードを標準エラーに表示） / 2 引数エラー /
            3 承認ゲート不合格 / 4 データ不足（学習・評価に使える生成物を作らずに停止）

標準出力・標準エラーには固定の分類コードと集計値のみを出し、上流の応答本文・URL・例外メッセージ・
鍵・個別のユーザー ID・商品 ID・商品名を出さない。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ML_ROOT = Path(__file__).resolve().parents[1]
if str(ML_ROOT) not in sys.path:
    sys.path.insert(0, str(ML_ROOT))

import pyarrow as pa  # noqa: E402
import pyarrow.compute as pc  # noqa: E402
from src.data_pipeline import download as dl  # noqa: E402
from src.data_pipeline import (  # noqa: E402
    eda,
    fsutil,
    leakcheck,
    preprocess,
    quality,
    split,
    synthetic,
)
from src.data_pipeline.config import ConfigError, PipelineConfig, load_config  # noqa: E402
from src.data_pipeline.manifest import (  # noqa: E402
    GATE_MESSAGES,
    METADATA_ERRORS,
    ManifestError,
    MetadataError,
    check_gate,
    fetch_and_build_manifest,
    load_approval,
    load_manifest,
    selection_digest,
    validate_manifest,
    write_json_atomic,
)
from src.data_pipeline.schema import PRICE_ITEMS_SCHEMA, SchemaError  # noqa: E402

SYNTHETIC_DIR = "cache/data_pipeline/synthetic"
EXIT_INSUFFICIENT = 4


class DataInsufficientError(Exception):
    """学習・評価に使えるデータがない（固定コードと理由の定数のみ）."""

    def __init__(self, reasons: list[str]) -> None:
        super().__init__("E_DATA_INSUFFICIENT")
        self.code = "E_DATA_INSUFFICIENT"
        self.reasons = reasons


class InputError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def emit(out: Any, payload: Any) -> None:
    out.write(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


# ---------------------------------------------------------------- 入出力の場所


class Context:
    def __init__(self, cfg: PipelineConfig, source: str, synthetic_dir: Path | None) -> None:
        self.cfg = cfg
        self.source = source
        if source == "synthetic":
            if synthetic_dir is not None:
                # 利用者が明示した合成データの基準ディレクトリ（解決済み）を信頼できる起点とする
                base = synthetic_dir
                base.mkdir(parents=True, exist_ok=True)
                self.root = fsutil.check_trusted_root(base)
            else:
                base = cfg.ml_root / SYNTHETIC_DIR
                self.root = cfg.ml_root
            self.raw = base / "raw"
            self.interim = base / "interim"
            self.processed = base / "processed"
            self.reports = base / "reports"
            self.key_path = base / "pseudonym.key"
        else:
            self.root = cfg.ml_root
            self.raw = cfg.revision_raw_dir
            self.interim = cfg.interim_dir / cfg.revision
            self.processed = cfg.processed_dir / cfg.revision
            self.reports = cfg.reports_dir / cfg.revision
            self.key_path = cfg.pseudonym_key_path
        for p in (self.raw, self.interim, self.processed, self.reports, self.key_path):
            fsutil.check_no_symlinks(self.root, p)

    @property
    def price_dir(self) -> Path:
        return self.processed / "price"

    @property
    def rec_dir(self) -> Path:
        return self.processed / "rec"

    def shards(self) -> list[tuple[str, Path]]:
        if self.source == "real":
            manifest = load_manifest(self.cfg.manifest_path)
            paths = dl.verified_local_files(self.cfg, manifest)
            return [(f["path"], p) for f, p in zip(manifest["files"], paths, strict=True)]
        fsutil.check_no_symlinks(self.root, self.raw)
        found = sorted(self.raw.glob("2023??01/*.parquet"))
        if not found:
            raise SchemaError("S_NO_FILES")
        for p in found:
            fsutil.regular_file_or_none(self.root, p)
        return [(p.relative_to(self.raw).as_posix(), p) for p in found]

    def write_json(self, path: Path, payload: Any) -> None:
        write_json_atomic(path, payload, root=self.root)

    def write_table(self, table: pa.Table, path: Path) -> None:
        preprocess.write_parquet_atomic(table, path, root=self.root)

    def read_json(self, path: Path, required: bool = True) -> Any:
        st = fsutil.regular_file_or_none(self.root, path)
        if st is None:
            if required:
                raise InputError("E_INPUT_MISSING")
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"), parse_constant=_reject_constant)
        except (ValueError, UnicodeDecodeError):
            raise InputError("E_INPUT_CORRUPT") from None

    def read_table(self, path: Path) -> pa.Table:
        try:
            return leakcheck.read_output(self.root, path)
        except quality.InvariantError as e:
            raise InputError(
                "E_INPUT_MISSING" if e.code == "I_FILE_MISSING" else "E_INPUT_CORRUPT"
            ) from None


def _reject_constant(_name: str) -> Any:
    raise ValueError("non-finite constant")


# ---------------------------------------------------------------- 取得系


def cmd_plan(cfg: PipelineConfig, args: argparse.Namespace, out: Any) -> int:
    summary: dict[str, Any] = {
        "repo_id": cfg.repo_id,
        "revision": cfg.revision,
        "months": list(cfg.months),
        "shards_per_month": cfg.shards_per_month,
        "selection_seed": cfg.selection_seed,
        "budget_bytes": cfg.budget_bytes,
        "network": "none (plan is offline)",
    }
    try:
        manifest = load_manifest(cfg.manifest_path)
        validate_manifest(manifest, cfg)
    except ManifestError as e:
        summary["manifest"] = {"status": "unavailable", "code": e.code}
        emit(out, summary)
        return 0
    summary["manifest"] = {
        "digest": selection_digest(manifest),
        "license_tag": manifest["dataset"]["license_tag"],
        "metadata_fetched_at_utc": manifest["metadata_fetched_at_utc"],
        "months": manifest["months"],
        "files": [[f["path"], f["size"]] for f in manifest["files"]],
        "total_bytes": manifest["total_bytes"],
    }
    gate = check_gate(cfg, manifest, load_approval(cfg.approval_path))
    summary["gate"] = {"passed": not gate, "failures": gate}
    summary["local"] = [fr.__dict__ for fr in dl.plan_downloads(cfg, manifest)]
    record = dl.load_record(cfg, manifest)
    summary["acquisition_record"] = (
        None
        if record is None
        else {
            "cumulative_bytes_received": record["cumulative_bytes_received"],
            "reservation_pending": record["reservation"] is not None,
        }
    )
    emit(out, summary)
    return 0


def cmd_manifest(cfg: PipelineConfig, args: argparse.Namespace, out: Any) -> int:
    if not args.fetch_metadata:
        out.write("メタデータ取得には --fetch-metadata が必要です（通信は行っていません）\n")
        return 2
    manifest = fetch_and_build_manifest(cfg)
    validate_manifest(manifest, cfg)
    if args.write:
        write_json_atomic(cfg.manifest_path, manifest, root=cfg.ml_root)
    emit(
        out,
        {
            "written": bool(args.write),
            "digest": selection_digest(manifest),
            "months": manifest["months"],
            "total_bytes": manifest["total_bytes"],
        },
    )
    return 0


def cmd_check_approval(cfg: PipelineConfig, args: argparse.Namespace, out: Any) -> int:
    manifest = load_manifest(cfg.manifest_path)
    validate_manifest(manifest, cfg)
    gate = check_gate(cfg, manifest, load_approval(cfg.approval_path))
    emit(
        out,
        {
            "passed": not gate,
            "failures": [{"code": g, "message": GATE_MESSAGES[g]} for g in gate],
            "manifest_digest": selection_digest(manifest),
            "note": "承認ゲートは誤操作防止のローカル制御であり、利用許諾ではない",
        },
    )
    return 0 if not gate else 3


def cmd_download(cfg: PipelineConfig, args: argparse.Namespace, out: Any) -> int:
    manifest = load_manifest(cfg.manifest_path)
    if args.recover:
        summary = dl.recover_aborted(cfg, manifest)
        emit(out, {"recover": summary, "network": "none"})
        return 0
    approval = load_approval(cfg.approval_path)

    def reload() -> tuple[dict[str, Any], dict[str, Any] | None]:
        return load_manifest(cfg.manifest_path), load_approval(cfg.approval_path)

    result = dl.acquire(cfg, manifest, approval, execute=args.execute, reload=reload)
    emit(
        out,
        {
            "executed": result.executed,
            "gate_failures": result.gate_failures,
            "bytes_received": result.bytes_received,
            "prior_bytes_received": result.prior_bytes_received,
            "files": [fr.__dict__ for fr in result.files],
            "note": None if args.execute else "dry-run（通信していません）",
        },
    )
    if not args.execute and result.gate_failures:
        return 3
    return 0


# ---------------------------------------------------------------- 前処理系


def cmd_validate(ctx: Context, out: Any) -> int:
    shards = ctx.shards()
    report = quality.quality_report(
        [p for _, p in shards], ctx.cfg.splits, [label for label, _ in shards]
    )
    ctx.write_json(ctx.reports / "quality.json", report)
    emit(out, {k: v for k, v in report.items() if k != "policies"})
    return 0


def cmd_build_price(ctx: Context, out: Any) -> int:
    items, excluded, stats = preprocess.build_price_items(ctx.shards())
    stats["data_status"] = "ok" if items.num_rows else "empty"
    ctx.write_table(items, ctx.interim / "price_items_all.parquet")
    ctx.write_table(excluded, ctx.interim / "price_excluded.parquet")
    ctx.write_json(ctx.interim / "price_stats.json", stats)
    emit(out, stats)
    return 0


SPLIT_OUTPUTS = ("train.parquet", "valid.parquet", "holdout/test.parquet")


def _remove_split_outputs(ctx: Context) -> None:
    """前回の分割済みファイルを削除する（不完全な生成物を学習可能なデータとして残さない）."""
    for rel in (*SPLIT_OUTPUTS, "excluded_out_of_period.parquet", "split_record.json"):
        fsutil.remove_if_exists(ctx.root, ctx.price_dir / rel)


def cmd_split(ctx: Context, out: Any) -> int:
    cfg = ctx.cfg
    items = ctx.read_table(ctx.interim / "price_items_all.parquet")
    if items.schema != PRICE_ITEMS_SCHEMA:
        raise InputError("E_INPUT_CORRUPT")
    marked, out_of_period, record = split.split_items(
        items,
        cfg.splits,
        cfg.data_seed,
        cfg.sample_sizes,
        cfg.generic_title_max_tokens,
        cfg.generic_title_min_count,
    )
    _remove_split_outputs(ctx)
    if record["insufficient"]:
        # 0 件の分割がある場合は分割ファイルを作らず、記録のみを残して停止する
        ctx.write_json(ctx.price_dir / "split_record.json", record)
        raise DataInsufficientError(record["insufficient"])
    quality.check_price_invariants(marked, cfg.splits)
    base = ctx.price_dir
    for s in ("train", "valid"):
        ctx.write_table(marked.filter(pc.equal(marked["split"], s)), base / f"{s}.parquet")
    # test は最終評価専用として別ディレクトリに分ける（学習・デバッグ中に読み込まない）
    ctx.write_table(
        marked.filter(pc.equal(marked["split"], "test")), base / "holdout" / "test.parquet"
    )
    ctx.write_table(out_of_period, base / "excluded_out_of_period.parquet")
    ctx.write_json(base / "split_record.json", record)  # 内部記録（品質検証用、test の分布を含む）
    emit(out, split.public_split_record(record))  # 通常出力は test の詳細分布を含めない
    return 0


def load_split_items(ctx: Context) -> pa.Table:
    tables = leakcheck.load_price_files(ctx.root, ctx.price_dir)
    return pa.concat_tables([tables[s] for s in split.SPLITS])


def cmd_build_rec(ctx: Context, out: Any) -> int:
    cfg = ctx.cfg
    events_path = ctx.rec_dir / "events.parquet"
    outputs_exist = fsutil.regular_file_or_none(ctx.root, events_path) is not None
    key = preprocess.load_key(ctx.root, ctx.key_path, create=True, outputs_exist=outputs_exist)
    events, stats = preprocess.build_rec_events(
        ctx.shards(), key, cfg.data_seed, cfg.sequence_fraction, cfg.splits
    )
    leakcheck.check_rec_events(events, stats, cfg.splits)
    if events.num_rows == 0:
        for rel in ("events.parquet", "rec_stats.json"):
            fsutil.remove_if_exists(ctx.root, ctx.rec_dir / rel)
        raise DataInsufficientError(["no_events"])
    ctx.write_table(events, events_path)
    ctx.write_json(ctx.rec_dir / "rec_stats.json", stats)
    emit(out, stats)
    return 0


def cmd_eda(ctx: Context, out: Any) -> int:
    has_split = fsutil.regular_file_or_none(ctx.root, ctx.price_dir / "train.parquet") is not None
    report = eda.build_eda(
        ctx.shards(),
        load_split_items(ctx) if has_split else None,
        ctx.read_json(ctx.interim / "price_stats.json", required=False),
        ctx.read_json(ctx.price_dir / "split_record.json", required=False),
        ctx.read_json(ctx.rec_dir / "rec_stats.json", required=False),
        ctx.read_json(ctx.reports / "quality.json", required=False),
        ctx.source,
    )
    ctx.write_json(ctx.reports / "eda.json", report)
    emit(
        out,
        {
            "written": "eda.json",
            "events": report["events"].get("events"),
            "price_items": report["price_items"],
        },
    )
    return 0


def cmd_leak_check(ctx: Context, out: Any) -> int:
    cfg = ctx.cfg
    shards = ctx.shards()
    record = ctx.read_json(ctx.price_dir / "split_record.json")
    result: dict[str, Any] = {
        "price": leakcheck.run_price_checks(
            ctx.root, ctx.price_dir, ctx.interim, shards, record, cfg
        )
    }
    events = ctx.read_table(ctx.rec_dir / "events.parquet")
    stats = ctx.read_json(ctx.rec_dir / "rec_stats.json")
    rec = leakcheck.check_rec_events(events, stats, cfg.splits)
    key = preprocess.load_key(ctx.root, ctx.key_path, create=False, outputs_exist=True)
    rec.update(leakcheck.check_rec_against_source(events, stats, shards, key, cfg))
    result["rec"] = rec
    result["scope"] = {
        "full": "スキーマ・禁止列・分割ファイル整合・時刻・一意性・ラベル・近似重複の再計算・"
        "分割記録とサンプリング・推薦イベントの重複/順序/件数",
        "sampled": "由来行・最早観測・除外理由・推薦系列の元データ照合（固定シード）",
    }
    result["status"] = "passed"
    ctx.write_json(ctx.reports / "leak_check.json", result)
    emit(out, result)
    return 0


def cmd_demo_synthetic(ctx: Context, args: argparse.Namespace, out: Any) -> int:
    cfg = ctx.cfg
    fsutil.safe_mkdir(ctx.root, ctx.raw)
    synthetic.generate(
        ctx.raw, cfg.months, cfg.shards_per_month, seed=args.synthetic_seed, n_items=args.n_items
    )
    for step in (cmd_validate, cmd_build_price, cmd_split, cmd_build_rec, cmd_eda, cmd_leak_check):
        out.write(f"== {step.__name__.removeprefix('cmd_')} ==\n")
        code = step(ctx, out)
        if code != 0:
            return code
    return 0


# ---------------------------------------------------------------- 引数・実行


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="MerRec データ取得・共通前処理（ML-00-D1）")
    p.add_argument("--config", type=Path, default=None, help="設定ファイル（既定: merrec.toml）")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("plan", help="取得計画と承認状態の表示（通信しない）")
    m = sub.add_parser("manifest", help="Hub メタデータから manifest を生成（メタデータのみ通信）")
    m.add_argument("--fetch-metadata", action="store_true", help="Hub API へのアクセスを許可する")
    m.add_argument("--write", action="store_true", help="manifest_path に保存する")
    sub.add_parser("check-approval", help="承認ゲートの検査（通信しない）")
    d = sub.add_parser("download", help="データ取得（既定は dry-run）")
    g = d.add_mutually_exclusive_group()
    g.add_argument("--execute", action="store_true", help="承認ゲート合格時に実際に取得する")
    g.add_argument(
        "--recover",
        action="store_true",
        help="異常終了した取得の予約を消費扱いで精算する（通信しない。追加予算は発生しない）",
    )
    for name, help_text in (
        ("validate", "データ品質検証"),
        ("build-price", "価格予測用データ生成（最早観測価格）"),
        ("split", "時系列分割・近似重複除外・サンプリング"),
        ("build-rec", "推薦評価用データ生成"),
        ("eda", "EDA（集計値のみ）"),
        ("leak-check", "データリーク検証"),
        ("demo-synthetic", "合成データで validate〜leak-check を一括実行"),
    ):
        sp = sub.add_parser(name, help=help_text)
        sp.add_argument("--source", choices=("synthetic", "real"), default="synthetic")
        sp.add_argument("--synthetic-dir", type=Path, default=None)
        if name == "demo-synthetic":
            sp.add_argument("--synthetic-seed", type=int, default=20231001)
            sp.add_argument("--n-items", type=int, default=3000)
    args = p.parse_args(argv)
    if args.command == "demo-synthetic" and args.source != "synthetic":
        p.error("demo-synthetic は --source synthetic のみ")
    return args


ERROR_TABLES = (
    METADATA_ERRORS,
    dl.DOWNLOAD_ERRORS,
)
LOCAL_IO_MESSAGE = "ローカルファイルの読み書きに失敗しました（詳細は出力しません）"


def _dispatch(args: argparse.Namespace, out: Any) -> int:
    cfg = load_config(args.config) if args.config else load_config()
    if args.command == "plan":
        return cmd_plan(cfg, args, out)
    if args.command == "manifest":
        return cmd_manifest(cfg, args, out)
    if args.command == "check-approval":
        return cmd_check_approval(cfg, args, out)
    if args.command == "download":
        return cmd_download(cfg, args, out)
    synth_dir = args.synthetic_dir.resolve() if args.synthetic_dir else None
    ctx = Context(cfg, args.source, synth_dir)
    if args.command == "demo-synthetic":
        return cmd_demo_synthetic(ctx, args, out)
    handler = {
        "validate": cmd_validate,
        "build-price": cmd_build_price,
        "split": cmd_split,
        "build-rec": cmd_build_rec,
        "eda": cmd_eda,
        "leak-check": cmd_leak_check,
    }[args.command]
    return handler(ctx, out)


def main(argv: list[str] | None = None, out: Any = None, err: Any = None) -> int:
    out = out or sys.stdout
    err = err or sys.stderr
    args = parse_args(argv)
    try:
        return _dispatch(args, out)
    except dl.DownloadError as e:
        msg = dl.DOWNLOAD_ERRORS.get(e.code, "取得エラー")
        status = f" status={e.status}" if isinstance(e.status, int) else ""
        err.write(f"error: {e.code}{status}: {msg}\n")
        return 3 if e.code == "D_GATE" else 1
    except MetadataError as e:
        status = f" status={e.status}" if isinstance(e.status, int) else ""
        err.write(f"error: {e.code}{status}: {METADATA_ERRORS.get(e.code, '')}\n")
        return 1
    except DataInsufficientError as e:
        err.write(f"error: {e.code}: データ不足のため停止しました reasons={','.join(e.reasons)}\n")
        return EXIT_INSUFFICIENT
    except preprocess.KeyFileError as e:
        err.write(f"error: {e.code}: {preprocess.KEY_ERRORS.get(e.code, '')}\n")
        return 1
    except fsutil.PathSafetyError as e:
        err.write(f"error: {e.code}: 保存先がシンボリックリンクを含むか、許可範囲外です\n")
        return 1
    except InputError as e:
        messages = {
            "E_INPUT_MISSING": "前段の出力が見つかりません",
            "E_INPUT_CORRUPT": "前段の出力を読み込めないか、形式が不正です",
        }
        err.write(f"error: {e.code}: {messages.get(e.code, '')}\n")
        return 1
    except (ConfigError, ManifestError, SchemaError, quality.InvariantError) as e:
        code = getattr(e, "code", None) or "E_CONFIG"
        cols = getattr(e, "columns", ())
        detail = f" columns={','.join(cols)}" if cols else ""
        err.write(f"error: {code}{detail}\n")
        return 1
    except FileNotFoundError:
        err.write("error: E_INPUT_MISSING: 前段の出力が見つかりません\n")
        return 1
    except OSError:
        err.write(f"error: E_LOCAL_IO: {LOCAL_IO_MESSAGE}\n")
        return 1
    except pa.ArrowException:
        err.write("error: E_DATA_UNREADABLE: データを読み込めません（詳細は出力しません）\n")
        return 1
    except Exception as e:  # 想定外の例外: 型名のみ表示し、メッセージ・トレースバックは出さない
        err.write(f"error: E_UNEXPECTED: 想定外のエラー（type={type(e).__name__}）\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
