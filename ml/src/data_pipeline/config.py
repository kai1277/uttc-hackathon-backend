"""設定の読み込みと検証（TOML、標準ライブラリのみ）."""

from __future__ import annotations

import datetime as dt
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import fsutil

ML_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = ML_ROOT / "configs" / "data_pipeline" / "merrec.toml"

FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
MONTH_RE = re.compile(r"^2023(0[5-9]|10)01$")
# 生成物を書き込んでよいディレクトリ（いずれも Git 管理外）
WRITABLE_ROOTS = ("data", "artifacts", "cache")
# 1 回の read・1 リクエストの本文の上限値として許容する最大値（bool・0・負数は不可）
CHUNK_BYTES_LIMIT = 16 * 1024 * 1024
METADATA_MAX_BYTES_LIMIT = 50_000_000


class ConfigError(Exception):
    """設定の不備（メッセージは固定文と設定キー名のみ）."""


def parse_utc(text: str) -> dt.datetime:
    if not isinstance(text, str) or not text.endswith("Z"):
        raise ConfigError("UTC の日時は末尾 Z の ISO 8601 で指定してください")
    try:
        value = dt.datetime.fromisoformat(text[:-1] + "+00:00")
    except ValueError:
        raise ConfigError("日時を解析できません") from None
    return value.astimezone(dt.UTC)


def resolve_under(root: Path, relative: str, allowed: tuple[str, ...]) -> Path:
    """ML_ROOT 配下の許可ディレクトリ内のパスを字句的に組み立てて返す.

    ``..``・絶対パス・バックスラッシュを拒否し、resolve() でリンクを辿らない。既存の要素に
    シンボリックリンクがあれば拒否する（許可範囲内を指すリンクも一律に拒否。ML00D1-R1-07）。
    未作成の要素は、書き込み時に fsutil.safe_mkdir で再確認する。
    """
    try:
        parts = fsutil.relative_parts(relative)
    except fsutil.PathSafetyError:
        raise ConfigError("パスは ml/ からの相対パスで指定してください") from None
    if parts[0] not in allowed:
        raise ConfigError("許可されていない保存先です")
    path = Path(root).joinpath(*parts)
    try:
        fsutil.check_no_symlinks(root, path)
    except fsutil.PathSafetyError:
        raise ConfigError("保存先にシンボリックリンクが含まれるか、検証できません") from None
    return path


def _pos_int(section: dict[str, Any], key: str, upper: int) -> int:
    value = _get(section, key, int)
    if not 0 < value <= upper:
        raise ConfigError(f"設定値の範囲が不正です: {key}")
    return value


@dataclass(frozen=True)
class Splits:
    train_start: dt.datetime
    valid_start: dt.datetime
    test_start: dt.datetime
    test_end: dt.datetime

    def __post_init__(self) -> None:
        if not (self.train_start < self.valid_start < self.test_start < self.test_end):
            raise ConfigError("分割境界は train < valid < test < end の順である必要があります")


@dataclass(frozen=True)
class PipelineConfig:
    repo_id: str
    repo_type: str
    revision: str
    license: str
    months: tuple[str, ...]
    shards_per_month: int
    selection_seed: int
    budget_bytes: int
    manifest_path: Path
    approval_path: Path
    raw_dir: Path
    timeout_seconds: float
    metadata_max_bytes: int
    chunk_bytes: int
    splits: Splits
    interim_dir: Path
    processed_dir: Path
    reports_dir: Path
    pseudonym_key_path: Path
    data_seed: int
    generic_title_max_tokens: int
    generic_title_min_count: int
    sample_sizes: dict[str, int]
    sequence_fraction: float
    ml_root: Path = ML_ROOT

    @property
    def revision_raw_dir(self) -> Path:
        return self.raw_dir / self.revision


def _get(section: dict[str, Any], key: str, kind: type | tuple[type, ...]) -> Any:
    if key not in section:
        raise ConfigError(f"設定キーがありません: {key}")
    value = section[key]
    if isinstance(value, bool) or not isinstance(value, kind):
        raise ConfigError(f"設定値の型が不正です: {key}")
    return value


def from_dict(raw: dict[str, Any], ml_root: Path = ML_ROOT) -> PipelineConfig:
    try:
        ds, acq, sp = raw["dataset"], raw["acquisition"], raw["splits"]
        proc, nd, smp, rec = (
            raw["processing"],
            raw["near_duplicate"],
            raw["sampling"],
            raw["recommendation"],
        )
    except (KeyError, TypeError):
        raise ConfigError("設定のセクションが不足しています") from None
    if not all(isinstance(x, dict) for x in (ds, acq, sp, proc, nd, smp, rec)):
        raise ConfigError("設定のセクションが不正です")
    ml_root = Path(ml_root)
    if not ml_root.is_absolute() or ml_root != ml_root.resolve():
        raise ConfigError("ML ルートは解決済みの絶対パスである必要があります")

    revision = _get(ds, "revision", str)
    if not FULL_SHA_RE.match(revision):
        raise ConfigError("revision は 40 桁の完全なコミット SHA で指定してください")
    months = tuple(_get(ds, "months", list))
    if not months or any(not isinstance(m, str) or not MONTH_RE.match(m) for m in months):
        raise ConfigError("months が不正です（2023-05〜10 の YYYYMM01）")
    if list(months) != sorted(set(months)):
        raise ConfigError("months は重複なく昇順で指定してください")
    shards_per_month = _get(ds, "shards_per_month", int)
    budget = _get(acq, "budget_bytes", int)
    if shards_per_month < 1 or budget < 1:
        raise ConfigError("shards_per_month と budget_bytes は正の整数です")
    timeout = float(_get(acq, "timeout_seconds", (int, float)))
    if not 0 < timeout <= 600:
        raise ConfigError("timeout_seconds は 0 より大きく 600 以下です")
    fraction = float(_get(rec, "sequence_fraction", (int, float)))
    if not 0 < fraction <= 1:
        raise ConfigError("sequence_fraction は (0, 1] です")
    sizes = {k: _get(smp, k, int) for k in ("dev", "main", "compare")}
    for key in ("generic_title_max_tokens", "generic_title_min_count"):
        if _get(nd, key, int) < 1:
            raise ConfigError(f"設定値の範囲が不正です: {key}")
    for section, key in ((ds, "selection_seed"), (proc, "data_seed")):
        if _get(section, key, int) < 0:
            raise ConfigError(f"設定値の範囲が不正です: {key}")
    if not 0 < sizes["dev"] <= sizes["main"] <= sizes["compare"]:
        raise ConfigError("サンプル数は 0 < dev <= main <= compare です")

    configs_only = ("configs",)
    return PipelineConfig(
        repo_id=_get(ds, "repo_id", str),
        repo_type=_get(ds, "repo_type", str),
        revision=revision,
        license=_get(ds, "license", str),
        months=months,
        shards_per_month=shards_per_month,
        selection_seed=_get(ds, "selection_seed", int),
        budget_bytes=budget,
        manifest_path=resolve_under(ml_root, _get(acq, "manifest_path", str), configs_only),
        approval_path=resolve_under(ml_root, _get(acq, "approval_path", str), configs_only),
        raw_dir=resolve_under(ml_root, _get(acq, "raw_dir", str), ("data",)),
        timeout_seconds=timeout,
        metadata_max_bytes=_pos_int(acq, "metadata_max_bytes", METADATA_MAX_BYTES_LIMIT),
        chunk_bytes=_pos_int(acq, "chunk_bytes", CHUNK_BYTES_LIMIT),
        splits=Splits(
            parse_utc(_get(sp, "train_start", str)),
            parse_utc(_get(sp, "valid_start", str)),
            parse_utc(_get(sp, "test_start", str)),
            parse_utc(_get(sp, "test_end", str)),
        ),
        interim_dir=resolve_under(ml_root, _get(proc, "interim_dir", str), WRITABLE_ROOTS),
        processed_dir=resolve_under(ml_root, _get(proc, "processed_dir", str), WRITABLE_ROOTS),
        reports_dir=resolve_under(ml_root, _get(proc, "reports_dir", str), WRITABLE_ROOTS),
        pseudonym_key_path=resolve_under(
            ml_root, _get(proc, "pseudonym_key_path", str), ("cache",)
        ),
        data_seed=_get(proc, "data_seed", int),
        generic_title_max_tokens=_get(nd, "generic_title_max_tokens", int),
        generic_title_min_count=_get(nd, "generic_title_min_count", int),
        sample_sizes=sizes,
        sequence_fraction=fraction,
        ml_root=ml_root,
    )


def load_config(path: Path = DEFAULT_CONFIG, ml_root: Path = ML_ROOT) -> PipelineConfig:
    try:
        with open(path, "rb") as f:
            raw = tomllib.load(f)
    except FileNotFoundError:
        raise ConfigError("設定ファイルが見つかりません") from None
    except (tomllib.TOMLDecodeError, UnicodeDecodeError):
        raise ConfigError("設定ファイルを解析できません") from None
    except OSError:
        raise ConfigError("設定ファイルを読み込めません") from None
    return from_dict(raw, ml_root)
