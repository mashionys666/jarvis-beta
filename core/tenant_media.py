"""Size and type checks for signed tenant delivery payloads."""

from __future__ import annotations

import base64
import re
from pathlib import Path

MAX_IMAGE_BYTES = 2 * 1024 * 1024
MAX_MESSAGE_BYTES = 2000
MAX_CHUNKS = 4
MAX_OUTBOX_CHUNKS = 12
MAX_BODY_BYTES = 3 * 1024 * 1024
_IMAGE_NAME = re.compile(r"[\w.-]{1,100}\.(?:png|jpe?g)", re.IGNORECASE)
_PNG = b"\x89PNG\r\n\x1a\n"
_JPEG = b"\xff\xd8\xff"


def _image(name: str, raw: bytes) -> tuple[str, bytes]:
    if not isinstance(name, str) or not _IMAGE_NAME.fullmatch(name) or name.startswith("."):
        raise ValueError("invalid_image_name")
    magic = _PNG if name.lower().endswith(".png") else _JPEG
    if not raw.startswith(magic):
        raise ValueError("invalid_image_type")
    return name, raw


def encode_image(path: Path) -> dict[str, str]:
    path = Path(path)
    with path.open("rb") as stream:
        raw = stream.read(MAX_IMAGE_BYTES + 1)
    if len(raw) > MAX_IMAGE_BYTES:
        raise ValueError("image_too_large")
    clean_name = re.sub(r"[^\w.-]", "_", path.stem).strip("._")[:80] or "diagram"
    name, raw = _image(clean_name + path.suffix.lower(), raw)
    return {"name": name, "data_b64": base64.b64encode(raw).decode("ascii")}


def encode_images(paths: list[Path]) -> list[dict[str, str]]:
    images = []
    remaining = MAX_IMAGE_BYTES
    for path in paths[:2]:
        try:
            image = encode_image(path)
            size = len(base64.b64decode(image["data_b64"]))
            if size <= remaining:
                images.append(image)
                remaining -= size
        except (OSError, ValueError):
            continue
    return images


def decode_images(value: object, *, maximum: int = 2) -> list[tuple[str, bytes]]:
    if not isinstance(value, list) or len(value) > maximum:
        raise ValueError("invalid_images")
    remaining = MAX_IMAGE_BYTES
    images = []
    for image in value:
        if not isinstance(image, dict) or set(image) != {"name", "data_b64"}:
            raise ValueError("invalid_image")
        b64 = image["data_b64"]
        if not isinstance(b64, str) or len(b64) > 4 * ((remaining + 2) // 3):
            raise ValueError("image_too_large")
        raw = base64.b64decode(b64, validate=True)
        if len(raw) > remaining:
            raise ValueError("image_too_large")
        images.append(_image(image["name"], raw))
        remaining -= len(raw)
    return images


def validate_chunks(value: object, *, maximum: int = MAX_CHUNKS, allow_empty: bool = False) -> list[str]:
    if not isinstance(value, list) or len(value) > maximum or (not value and not allow_empty):
        raise ValueError("invalid_chunks")
    if any(not isinstance(chunk, str) or not chunk.strip()
           or len(chunk.encode("utf-8")) > MAX_MESSAGE_BYTES for chunk in value):
        raise ValueError("invalid_chunk")
    return value


def trim_message(text: str, limit: int = MAX_MESSAGE_BYTES) -> str:
    return text.encode("utf-8")[:limit].decode("utf-8", errors="ignore")
