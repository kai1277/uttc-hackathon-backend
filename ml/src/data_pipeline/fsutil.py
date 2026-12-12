"""保存先の検証と原子的な書き込み（標準ライブラリのみ）.

方針（ML00D1-R1-07）:
- 信頼できる基準ディレクトリ（実データは ml/、合成データは --synthetic-dir の解決済みパス）を
  起点とし、そこから保存先までの**すべての既存要素がシンボリックリンクでない**ことを確認する。
  管理対象パス配下のシンボリックリンクは、許可範囲内を指すものも含めて一律に拒否する。
- パスは字句的に組み立て（resolve() でリンクを辿らない）、``..``・絶対パス・
  バックスラッシュを拒否する。
- 書き込みは同じディレクトリの一意な一時ファイル（O_EXCL・O_NOFOLLOW）に書いてから fsync し、
  os.replace で置き換え、ディレクトリも fsync する。

これは通常操作・偶発的な設定ミスに対する安全策であり、同じユーザー権限での悪意ある
ファイルシステム操作（検査と使用の間の差し替え等）に対する完全な隔離は保証しない。
"""

from __future__ import annotations

import json
import os
import secrets
import stat
from pathlib import Path, PurePosixPath
from typing import Any

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


class PathSafetyError(Exception):
    """保存先の制約違反（固定コードのみ。パス文字列は保持しない）."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def check_trusted_root(root: Path) -> Path:
    root = Path(root)
    if not root.is_absolute() or root != root.resolve():
        raise PathSafetyError("P_ROOT")  # 基準自体がリンクを含む・相対パス
    return root


def relative_parts(relative: str) -> tuple[str, ...]:
    """相対パス文字列を検証して要素に分ける（``..``・絶対・バックスラッシュ・空要素を拒否）."""
    if not isinstance(relative, str) or not relative or "\\" in relative or "\x00" in relative:
        raise PathSafetyError("P_INVALID")
    if relative.startswith("/") or any(p in ("", ".", "..") for p in relative.split("/")):
        raise PathSafetyError("P_INVALID")
    parts = PurePosixPath(relative).parts
    if not parts:
        raise PathSafetyError("P_INVALID")
    return parts


def under(root: Path, path: Path) -> tuple[str, ...]:
    """path が root 配下（root 自身を含む）であることを字句的に確認し、相対要素を返す."""
    root = check_trusted_root(root)
    path = Path(path)
    if not path.is_absolute():
        raise PathSafetyError("P_OUTSIDE")
    try:
        rel = path.relative_to(root)
    except ValueError:
        raise PathSafetyError("P_OUTSIDE") from None
    if any(p in ("..", ".") for p in rel.parts):
        raise PathSafetyError("P_OUTSIDE")
    return rel.parts


def check_no_symlinks(root: Path, path: Path) -> Path:
    """root から path までの既存要素にシンボリックリンクがないことを確認する（path 自身も含む）."""
    parts = under(root, path)
    current = Path(root)
    for part in parts:
        current = current / part
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            break  # 以降は未作成（作成時に safe_mkdir で再確認する）
        except OSError:
            raise PathSafetyError("P_UNREADABLE") from None
        if stat.S_ISLNK(st.st_mode):
            raise PathSafetyError("P_SYMLINK")
    return path


def safe_mkdir(root: Path, path: Path) -> Path:
    """root から順にディレクトリを作成し、各要素がリンクでない実ディレクトリであることを確認する."""
    parts = under(root, path)
    current = Path(root)
    for part in parts:
        current = current / part
        try:
            os.mkdir(current, 0o755)
        except FileExistsError:
            pass
        st = os.lstat(current)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise PathSafetyError("P_SYMLINK" if stat.S_ISLNK(st.st_mode) else "P_NOT_DIR")
    return path


def regular_file_or_none(root: Path, path: Path) -> os.stat_result | None:
    """既存の通常ファイルなら stat を返す。存在しなければ None。リンク・特殊ファイルは拒否."""
    check_no_symlinks(root, path)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode):
        raise PathSafetyError("P_NOT_FILE")
    return st


def fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return  # ディレクトリの fsync に対応しない環境
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def open_new_file(root: Path, path: Path, mode: int = 0o600) -> int:
    """新規ファイルを O_EXCL・O_NOFOLLOW で作成して fd を返す（既存・リンクは失敗）."""
    safe_mkdir(root, path.parent)
    check_no_symlinks(root, path)
    return os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | _NOFOLLOW, mode)


def _tmp_path(path: Path) -> Path:
    return path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")


def atomic_write_bytes(root: Path, path: Path, data: bytes, mode: int = 0o600) -> None:
    safe_mkdir(root, path.parent)
    regular_file_or_none(root, path)  # 既存の保存先がリンク・特殊ファイルなら拒否
    tmp = _tmp_path(path)
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | _NOFOLLOW, mode)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    fsync_dir(path.parent)


def atomic_write_json(root: Path, path: Path, payload: Any) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    atomic_write_bytes(root, path, text.encode("utf-8"))


def atomic_write_with(root: Path, path: Path, writer: Any) -> None:
    """writer(tmp_path) で一時ファイルを書かせてから原子的に置き換える（Parquet 用）."""
    safe_mkdir(root, path.parent)
    regular_file_or_none(root, path)
    tmp = _tmp_path(path)
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | _NOFOLLOW, 0o600)
    os.close(fd)
    try:
        writer(tmp)
        fd = os.open(tmp, os.O_RDONLY | _NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    fsync_dir(path.parent)


def remove_if_exists(root: Path, path: Path) -> bool:
    if regular_file_or_none(root, path) is None:
        return False
    os.unlink(path)
    return True
