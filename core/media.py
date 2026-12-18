"""Local media sniffing and pre-upload file validation."""

import asyncio
import struct
from collections.abc import Iterator
from pathlib import Path
from typing import Literal

MAX_IMAGE_BYTES = 20 * 1024 * 1024  # 20 MB
MAX_VIDEO_BYTES = 1024 * 1024 * 1024  # 1 GB
ALLOWED_VIDEO_EXTENSIONS = frozenset({".mp4", ".m4v", ".mov", ".3gp", ".avi"})
_QUICKTIME_TOP_ATOMS = frozenset({b"moov", b"mdat", b"wide", b"free", b"skip", b"pnot"})

_MAGIC_SIGNATURES: tuple[tuple[bytes, str], ...] = (
    (b"\xff\xd8\xff", ".jpg"),
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"GIF87a", ".gif"),
    (b"GIF89a", ".gif"),
)

_JPEG_ALIASES: frozenset[str] = frozenset({".jpg", ".jpeg", ".jpe"})

_JPEG_SOF_MARKERS: frozenset[int] = frozenset(
    {
        0xC0,
        0xC1,
        0xC2,
        0xC3,
        0xC5,
        0xC6,
        0xC7,
        0xC9,
        0xCA,
        0xCB,
        0xCD,
        0xCE,
        0xCF,
    }
)


def extension_from_magic(head: bytes) -> str | None:
    if len(head) < 3:
        return None
    for sig, ext in _MAGIC_SIGNATURES:
        if head.startswith(sig):
            return ext
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    return None


def _png_dimensions(data: bytes) -> tuple[int, int] | None:
    if len(data) < 24 or data[12:16] != b"IHDR":
        return None
    width = int.from_bytes(data[16:20], "big")
    height = int.from_bytes(data[20:24], "big")
    return (width, height) if width > 0 and height > 0 else None


def _gif_dimensions(data: bytes) -> tuple[int, int] | None:
    width = int.from_bytes(data[6:8], "little")
    height = int.from_bytes(data[8:10], "little")
    return (width, height) if width > 0 and height > 0 else None


def _parse_jpeg_sof(data: bytes, idx: int, seg_len: int) -> tuple[int, int] | None:
    if seg_len < 7:
        return None
    height = int.from_bytes(data[idx + 3 : idx + 5], "big")
    width = int.from_bytes(data[idx + 5 : idx + 7], "big")
    return (width, height) if width > 0 and height > 0 else None


def _next_jpeg_marker(data: bytes, idx: int, length: int) -> tuple[int, int] | None:
    if idx >= length or data[idx] != 0xFF:
        return None
    while idx < length and data[idx] == 0xFF:
        idx += 1
    if idx >= length:
        return None
    return data[idx], idx + 1


def _is_standalone_jpeg_marker(marker: int) -> bool:
    return marker in (0xD8, 0xD9, 0x00) or 0xD0 <= marker <= 0xD7


def _read_segment_length(data: bytes, idx: int, length: int) -> int | None:
    if idx + 2 > length:
        return None
    seg_len = int.from_bytes(data[idx : idx + 2], "big")
    if seg_len < 2 or idx + seg_len > length:
        return None
    return seg_len


def _jpeg_dimensions(data: bytes) -> tuple[int, int] | None:
    idx = 2
    length = len(data)
    while idx < length:
        res = _next_jpeg_marker(data, idx, length)
        if res is None:
            return None
        marker, idx = res
        if _is_standalone_jpeg_marker(marker):
            continue
        seg_len = _read_segment_length(data, idx, length)
        if seg_len is None:
            return None
        if marker in _JPEG_SOF_MARKERS:
            return _parse_jpeg_sof(data, idx, seg_len)
        idx += seg_len
    return None


def _webp_vp8_dimensions(data: bytes) -> tuple[int, int] | None:
    if len(data) < 30 or data[23:26] != b"\x9d\x01\x2a":
        return None
    width = int.from_bytes(data[26:28], "little") & 0x3FFF
    height = int.from_bytes(data[28:30], "little") & 0x3FFF
    return (width, height) if width > 0 and height > 0 else None


def _webp_vp8l_dimensions(data: bytes) -> tuple[int, int] | None:
    if len(data) < 25 or data[20] != 0x2F:
        return None
    packed = int.from_bytes(data[21:25], "little")
    width = (packed & 0x3FFF) + 1
    height = ((packed >> 14) & 0x3FFF) + 1
    return (width, height)


def _webp_vp8x_dimensions(data: bytes) -> tuple[int, int] | None:
    if len(data) < 30:
        return None
    width = int.from_bytes(data[24:27], "little") + 1
    height = int.from_bytes(data[27:30], "little") + 1
    return (width, height)


def _webp_dimensions(data: bytes) -> tuple[int, int] | None:
    if len(data) < 16 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return None
    subformat = data[12:16]
    if subformat == b"VP8 ":
        return _webp_vp8_dimensions(data)
    if subformat == b"VP8L":
        return _webp_vp8l_dimensions(data)
    if subformat == b"VP8X":
        return _webp_vp8x_dimensions(data)
    return None


def image_dimensions(data: bytes) -> tuple[int, int] | None:
    if len(data) < 10:
        return None
    magic = data[:4]
    if magic == b"\x89PNG":
        return _png_dimensions(data)
    if magic[:3] == b"GIF":
        return _gif_dimensions(data)
    if magic[:2] == b"\xff\xd8":
        return _jpeg_dimensions(data)
    if magic == b"RIFF":
        return _webp_dimensions(data)
    return None


def jpeg_exif_orientation(data: bytes) -> int:
    if data[:2] != b"\xff\xd8":
        return 1
    idx, length = 2, len(data)
    while (found := _next_jpeg_marker(data, idx, length)) is not None:
        marker, idx = found
        if _is_standalone_jpeg_marker(marker):
            continue
        seg_len = _read_segment_length(data, idx, length)
        if seg_len is None or marker in _JPEG_SOF_MARKERS:
            return 1
        if marker == 0xE1 and data[idx + 2 : idx + 8] == b"Exif\x00\x00":
            return _tiff_orientation(data[idx + 8 : idx + seg_len])
        idx += seg_len
    return 1


def _tiff_orientation(tiff: bytes) -> int:
    if len(tiff) < 8 or tiff[:2] not in (b"MM", b"II"):
        return 1
    order: Literal["big", "little"] = "big" if tiff[:2] == b"MM" else "little"
    ifd = int.from_bytes(tiff[4:8], order)
    for i in range(int.from_bytes(tiff[ifd : ifd + 2], order)):
        entry = tiff[ifd + 2 + 12 * i : ifd + 14 + 12 * i]
        if len(entry) == 12 and int.from_bytes(entry[:2], order) == 0x0112:
            value = int.from_bytes(entry[8:10], order)
            return value if 1 <= value <= 8 else 1
    return 1


def looks_like_video(head: bytes) -> bool:
    if len(head) >= 8 and head[4:8] == b"ftyp":
        return True
    return len(head) >= 4 and head[:4] == b"\x1a\x45\xdf\xa3"


_MP4_CONTAINER_BOXES = (b"moov", b"trak")
_TKHD_V0_PAYLOAD = 84


def _iter_mp4_boxes(
    data: bytes, start: int, end: int
) -> Iterator[tuple[bytes, int, int]]:
    pos = start
    while pos + 8 <= end:
        size, kind = struct.unpack_from(">I4s", data, pos)
        header = 8
        if size == 1 and pos + 16 <= end:
            size = struct.unpack_from(">Q", data, pos + 8)[0]
            header = 16
        elif size == 0:
            size = end - pos
        if size < header or pos + size > end:
            return
        yield kind, pos + header, pos + size
        pos += size


def _tkhd_dimensions(data: bytes, start: int, end: int) -> Iterator[tuple[int, int]]:
    for kind, body, box_end in _iter_mp4_boxes(data, start, end):
        if kind in _MP4_CONTAINER_BOXES:
            yield from _tkhd_dimensions(data, body, box_end)
        elif kind == b"tkhd" and box_end - body >= _TKHD_V0_PAYLOAD:
            w, h = struct.unpack_from(">II", data, box_end - 8)
            yield (w >> 16, h >> 16)


def mp4_track_dimensions(data: bytes) -> tuple[int, int] | None:
    """从 moov/trak/tkhd 读取最大视频轨宽高。"""
    return max(
        _tkhd_dimensions(data, 0, len(data)), key=lambda d: d[0] * d[1], default=None
    )


def adjust_key_extension(path: Path, data: bytes) -> Path:
    head = data[:12]
    actual = extension_from_magic(head)
    if actual is None:
        return path
    current = path.suffix.lower()
    if current == actual:
        return path
    if actual == ".jpg" and current in _JPEG_ALIASES:
        return path
    return path.with_suffix(actual)


def _is_supported_video_header(header: bytes) -> bool:
    """Check whether the first 12 bytes match a supported video container."""
    if len(header) < 12:
        return False
    box_type = header[4:8]
    if box_type == b"ftyp":
        return True
    if box_type in _QUICKTIME_TOP_ATOMS:
        atom_size = int.from_bytes(header[:4], "big")
        if atom_size == 1 or atom_size >= 8:
            return True
    return header[:4] == b"RIFF" and header[8:12] == b"AVI "


def _read_magic_header(path: Path) -> bytes:
    with path.open("rb") as fh:
        return fh.read(12)


async def validate_image_file(image_path: Path) -> None:
    """Validate image existence, size cap, and container magic bytes."""
    if not image_path.exists():
        raise FileNotFoundError(image_path)
    size = image_path.stat().st_size
    if size > MAX_IMAGE_BYTES:
        raise ValueError(
            f"Image too large: {size / 1_048_576:.1f} MB exceeds "
            f"{MAX_IMAGE_BYTES // 1_048_576} MB limit"
        )
    header = await asyncio.to_thread(_read_magic_header, image_path)
    if extension_from_magic(header) is None:
        raise ValueError(f"Not a supported image format: {image_path.name}")


async def validate_video_file(video_path: Path) -> None:
    """Validate video existence, extension, size cap, and container magic bytes."""
    if not video_path.exists():
        raise FileNotFoundError(video_path)
    if not video_path.is_file():
        raise ValueError(f"Video path is not a regular file: {video_path.name}")
    if video_path.suffix.lower() not in ALLOWED_VIDEO_EXTENSIONS:
        allowed = ", ".join(sorted(ALLOWED_VIDEO_EXTENSIONS))
        raise ValueError(
            f"Unsupported video extension {video_path.suffix!r} for {video_path.name}; "
            f"Flow accepts {allowed}"
        )
    size = video_path.stat().st_size
    if size <= 0:
        raise ValueError(f"Video file is empty: {video_path.name}")
    if size > MAX_VIDEO_BYTES:
        raise ValueError(
            f"Video too large: {size / 1_048_576:.1f} MB exceeds "
            f"{MAX_VIDEO_BYTES // 1_048_576} MB limit"
        )
    header = await asyncio.to_thread(_read_magic_header, video_path)
    if not _is_supported_video_header(header):
        raise ValueError(f"Not a supported video format: {video_path.name}")
