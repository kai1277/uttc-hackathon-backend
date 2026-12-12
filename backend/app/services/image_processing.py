"""画像の検証と再エンコード（docs/api-contract.md I7 の 3〜9、S1）。GCS・DB は操作しない。

- クライアントの Content-Type・拡張子は使わず、Pillow で開いた形式で判定する（JPEG / PNG / WebP）。
- 総画素数はデコード前にヘッダーの寸法で確認する。アニメーション画像は拒否する。
- 実際に全体をデコードし、EXIF Orientation を反映してから同じ形式で保存し直す。
  EXIF・位置情報・XMP・ICC 等のメタデータは引き継がない。
"""

import threading
import warnings
from dataclasses import dataclass
from io import BytesIO

from fastapi import status
from PIL import Image, ImageOps, UnidentifiedImageError

from app.errors import AppError, ServiceUnavailableError
from app.models.image_upload import IMAGE_MAX_BYTES

MAX_PIXELS = 20_000_000
# デコーダーの安全上限（これを超えると Pillow が DecompressionBombWarning / Error を出す）
Image.MAX_IMAGE_PIXELS = MAX_PIXELS

JPEG_QUALITY = 85
WEBP_QUALITY = 85

# 同時に処理する画像の数（20 メガピクセルの RGBA は 1 枚 80 MB 程度のメモリを使うため）
_PROCESSING_SLOTS = threading.BoundedSemaphore(2)
# 処理枠の待ち時間の上限（秒）。超えたら 503（待機スレッドでスレッドプールを埋めない）
PROCESSING_WAIT_SECONDS = 10


@dataclass(frozen=True)
class _Format:
    pil_format: str
    content_type: str
    extension: str


_FORMATS = {
    "JPEG": _Format("JPEG", "image/jpeg", "jpg"),
    "PNG": _Format("PNG", "image/png", "png"),
    "WEBP": _Format("WEBP", "image/webp", "webp"),
}
# Pillow が開けなかったときに「対応形式だが壊れている」と「非対応形式」を区別するためのシグネチャ
_SIGNATURES = (b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n")


class ImageProcessingBusyError(ServiceUnavailableError):
    code = "service_unavailable"


class PayloadTooLargeError(AppError):
    status_code = status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
    code = "payload_too_large"
    message = "画像のサイズは 5MB 以下にしてください"


class ImageDimensionsTooLargeError(AppError):
    status_code = status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
    code = "image_dimensions_too_large"
    message = "画像の解像度が大きすぎます"


class ProcessedImageTooLargeError(AppError):
    status_code = status.HTTP_413_REQUEST_ENTITY_TOO_LARGE
    code = "processed_image_too_large"
    message = "画像を処理できませんでした。サイズを小さくして再度お試しください"


class UnsupportedMediaTypeError(AppError):
    status_code = status.HTTP_415_UNSUPPORTED_MEDIA_TYPE
    code = "unsupported_media_type"
    message = "JPEG・PNG・WebP の画像を選択してください"


class CorruptedImageError(AppError):
    status_code = status.HTTP_415_UNSUPPORTED_MEDIA_TYPE
    code = "corrupted_image"
    message = "画像を読み込めませんでした"


class AnimatedImageError(AppError):
    status_code = status.HTTP_415_UNSUPPORTED_MEDIA_TYPE
    code = "animated_image_not_supported"
    message = "アニメーション画像は使用できません"


@dataclass(frozen=True)
class ProcessedImage:
    data: bytes
    content_type: str
    extension: str


def _looks_supported(data: bytes) -> bool:
    if data.startswith(_SIGNATURES):
        return True
    return data[:4] == b"RIFF" and data[8:12] == b"WEBP"


def _open(data: bytes) -> tuple[Image.Image, _Format]:
    try:
        img = Image.open(BytesIO(data), formats=list(_FORMATS))
    except UnidentifiedImageError:
        if _looks_supported(data):
            raise CorruptedImageError() from None
        raise UnsupportedMediaTypeError() from None
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise ImageDimensionsTooLargeError() from None
    except Exception:  # noqa: BLE001  ヘッダーの破損など
        raise CorruptedImageError() from None
    # スマートフォンの JPEG は付属画像（MPF）を持つことがあり、Pillow は MPO として開く。
    # MPO はアニメーションではないので JPEG として扱い、主画像（先頭）だけを使う
    fmt = _FORMATS.get("JPEG" if img.format == "MPO" else (img.format or ""))
    if fmt is None:  # pragma: no cover  formats で制限しているので通常は来ない
        raise UnsupportedMediaTypeError()
    return img, fmt


def _is_animated(img: Image.Image) -> bool:
    if img.format == "MPO":
        return False
    return bool(getattr(img, "is_animated", False)) or getattr(img, "n_frames", 1) > 1


def _strip_metadata(img: Image.Image) -> Image.Image:
    """ピクセルだけを持つ新しい画像（info の EXIF・ICC・XMP 等を引き継がない）。"""
    clean = img.copy()
    transparency = img.info.get("transparency")
    clean.info = {}
    if transparency is not None and clean.mode in ("P", "L", "RGB"):
        clean.info["transparency"] = transparency  # 透過はメタデータではなく画素の情報
    return clean


def _encode(img: Image.Image, fmt: _Format) -> bytes:
    out = BytesIO()
    if fmt.pil_format == "JPEG":
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        img.save(out, "JPEG", quality=JPEG_QUALITY, icc_profile=None, exif=b"")
    elif fmt.pil_format == "PNG":
        img.save(out, "PNG", optimize=True, icc_profile=None, exif=b"")
    else:
        if img.mode not in ("RGB", "RGBA"):
            has_alpha = img.mode in ("RGBA", "LA", "PA") or "transparency" in img.info
            img = img.convert("RGBA" if has_alpha else "RGB")
        img.save(out, "WEBP", quality=WEBP_QUALITY, icc_profile=None, exif=b"", xmp=b"")
    return out.getvalue()


def process_image(data: bytes) -> ProcessedImage:
    """検証して再エンコードした画像を返す。失敗時は 413 / 415 の AppError。"""
    if not 1 <= len(data) <= IMAGE_MAX_BYTES:
        raise PayloadTooLargeError()
    if not _PROCESSING_SLOTS.acquire(timeout=PROCESSING_WAIT_SECONDS):
        raise ImageProcessingBusyError()
    try:
        return _process(data)
    finally:
        _PROCESSING_SLOTS.release()


def _process(data: bytes) -> ProcessedImage:
    # warnings.catch_warnings() はスレッドセーフではない（同時処理でフィルターが入れ替わり得る）。
    # 画素数の上限はデコード前の寸法の確認（width * height > MAX_PIXELS）で保証しており、
    # この警告→エラーの変換は補助的な防御にすぎない
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        img, fmt = _open(data)
        with img:
            width, height = img.size
            if width <= 0 or height <= 0:
                raise CorruptedImageError()
            if width * height > MAX_PIXELS:
                raise ImageDimensionsTooLargeError()
            if _is_animated(img):
                raise AnimatedImageError()
            try:
                img.seek(0)
                img.load()
                oriented = ImageOps.exif_transpose(img)
                if oriented is None:  # pragma: no cover  in_place=False なら常に画像を返す
                    oriented = img
                clean = _strip_metadata(oriented)
                encoded = _encode(clean, fmt)
            except (Image.DecompressionBombError, Image.DecompressionBombWarning):
                raise ImageDimensionsTooLargeError() from None
            except Exception:  # noqa: BLE001  途中で切れたデータ・不正なチャンク等
                raise CorruptedImageError() from None
    if not 1 <= len(encoded) <= IMAGE_MAX_BYTES:
        raise ProcessedImageTooLargeError()
    return ProcessedImage(data=encoded, content_type=fmt.content_type, extension=fmt.extension)
