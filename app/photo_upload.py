import hashlib
from dataclasses import dataclass
from io import BytesIO

from PIL import Image, ImageOps, UnidentifiedImageError

from app.errors import ApiError

SUPPORTED_CONTENT_TYPES = {"image/jpeg", "image/png", "image/webp"}
FORMAT_CONTENT_TYPES = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp"}


# 목록 칸과 상세 화면용 축소본. 긴 변 기준 픽셀과 WebP 화질.
# 화질 80~82는 이 크기에서 원본(화질 90)과 눈으로 구분하기 어려운 선이다.
IMAGE_VARIANT_SPECS: dict[str, tuple[int, int]] = {"thumb": (400, 80), "medium": (1080, 82)}
IMAGE_SIZES = ("thumb", "medium", "full")


@dataclass(frozen=True, slots=True)
class ImageVariant:
    name: str
    content: bytes
    width: int
    height: int


@dataclass(frozen=True, slots=True)
class ProcessedPhoto:
    content: bytes
    content_type: str
    checksum: str
    width: int
    height: int
    variants: tuple[ImageVariant, ...] = ()


def variant_storage_key(original_key: str, name: str) -> str:
    """photos/{user}/{photo}/original.webp → photos/{user}/{photo}/{name}.webp"""
    directory, _, _ = original_key.rpartition("/")
    return f"{directory}/{name}.webp" if directory else f"{name}.webp"


def build_variants(image: Image.Image) -> tuple[ImageVariant, ...]:
    """원본보다 작아지는 크기만 만든다. 원본이 더 작으면 그 크기는 원본을 그대로 쓴다."""
    rgb = image.convert("RGB")
    variants = []
    for name, (long_edge, quality) in IMAGE_VARIANT_SPECS.items():
        width, height = rgb.size
        if max(width, height) <= long_edge:
            continue
        scale = long_edge / max(width, height)
        size = (max(1, round(width * scale)), max(1, round(height * scale)))
        resized = rgb.resize(size, Image.Resampling.LANCZOS)
        output = BytesIO()
        resized.save(output, format="WEBP", quality=quality, method=4, exif=b"")
        variants.append(ImageVariant(name, output.getvalue(), *size))
    return tuple(variants)


def build_variants_from_bytes(content: bytes) -> tuple[ImageVariant, ...]:
    with Image.open(BytesIO(content)) as source:
        return build_variants(ImageOps.exif_transpose(source))


def process_photo(
    content: bytes,
    content_type: str | None,
    *,
    max_bytes: int,
    min_width: int,
    min_height: int,
) -> ProcessedPhoto:
    if len(content) > max_bytes:
        mib = 1024 * 1024
        limit = f"{max_bytes // mib} MiB" if max_bytes % mib == 0 else f"{max_bytes:,}바이트"
        raise ApiError(
            413, "IMAGE_TOO_LARGE", f"사진 파일은 {limit} 이하여야 합니다. 크기를 줄여 다시 등록해 주세요.",
            params={"limit": limit if max_bytes % mib == 0 else f"{max_bytes:,} bytes"},
        )
    if content_type not in SUPPORTED_CONTENT_TYPES:
        raise ApiError(
            415, "UNSUPPORTED_IMAGE_FORMAT", "JPEG, PNG 또는 WEBP 사진만 등록할 수 있습니다."
        )
    try:
        with Image.open(BytesIO(content)) as source:
            detected_content_type = FORMAT_CONTENT_TYPES.get(source.format or "")
            if detected_content_type != content_type:
                raise ApiError(
                    415,
                    "IMAGE_CONTENT_TYPE_MISMATCH",
                    "파일 내용과 이미지 형식이 일치하지 않습니다.",
                )
            source.verify()
        with Image.open(BytesIO(content)) as source:
            normalized = ImageOps.exif_transpose(source)
            width, height = normalized.size
            if width < min_width or height < min_height:
                raise ApiError(
                    422,
                    "IMAGE_RESOLUTION_TOO_SMALL",
                    f"사진은 최소 {min_width}x{min_height} 픽셀이어야 합니다.",
                    params={"width": min_width, "height": min_height},
                )
            if abs(width / height - 0.8) > 0.01:
                raise ApiError(422, "INVALID_IMAGE_RATIO", "사진 비율은 4:5여야 합니다.")
            rgb = Image.new("RGB", normalized.size, "white")
            if normalized.mode in {"RGBA", "LA"}:
                rgb.paste(
                    normalized.convert("RGBA"), mask=normalized.convert("RGBA").getchannel("A")
                )
            else:
                rgb.paste(normalized.convert("RGB"))
            output = BytesIO()
            rgb.save(output, format="WEBP", quality=90, method=6, exif=b"")
            variants = build_variants(rgb)
    except ApiError:
        raise
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise ApiError(422, "INVALID_IMAGE", "올바른 이미지 파일이 아닙니다.") from exc
    sanitized = output.getvalue()
    return ProcessedPhoto(
        content=sanitized,
        content_type="image/webp",
        checksum=hashlib.sha256(sanitized).hexdigest(),
        width=width,
        height=height,
        variants=variants,
    )
