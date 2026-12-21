"""Return an image to the current authenticated WeChat request. No outbound tool."""
from __future__ import annotations

import base64
from contextvars import ContextVar
import io
import os
from pathlib import Path
import stat
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from core.paths import get_butler_runtime_dir, require_plain_path
from core.render.markdown import CODE_FENCE, inline_tokens
from core.tenant_media import MAX_IMAGE_BYTES, encode_images

CURRENT = ContextVar("wechat_reply_image", default=None)


def new_slot() -> str:
    return "wx-" + uuid4().hex[:20] + ".png"


def instruction() -> str:
    slot = CURRENT.get()
    if not slot:
        return ""
    return ("Reply directly in this WeChat conversation. Never run a separate push. "
            f"If creating an image, save it in your working directory as {slot} "
            f"(PNG, up to 2 MiB) and include ![caption]({slot}) in the reply.")


def _references(text):
    fence = ""
    for line in text.splitlines():
        marker = CODE_FENCE.match(line)
        if marker:
            if not fence:
                fence = marker[1][0]
            elif marker[1][0] == fence:
                fence = ""
        elif not fence and "![" in line:
            for kind, _, target in inline_tokens(line):
                if kind == "image" and target and not target.lower().startswith(("https:", "http:", "data:")):
                    yield target


def _matches(target, path):
    # Never open, resolve or stat a path supplied by model text.
    if target.lower().startswith("file:"):
        uri = urlsplit(target)
        if uri.netloc or uri.query or uri.fragment:
            return False
        return unquote(uri.path) == unquote(urlsplit(path.as_uri()).path)
    return target in (path.name, "./" + path.name, str(path), path.as_posix())


def _snapshot(path):
    from PIL import Image

    path = require_plain_path(path)
    st = path.stat()
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or not 0 < st.st_size <= MAX_IMAGE_BYTES:
        raise ValueError("invalid output")
    with path.open("rb") as f:
        if not os.path.samestat(st, os.fstat(f.fileno())):
            raise ValueError("changed output")
        raw = f.read(MAX_IMAGE_BYTES + 1)
    if len(raw) != st.st_size:
        raise ValueError("changed output")
    with Image.open(io.BytesIO(raw), formats=["PNG"]) as image:
        if image.width * image.height > 32_000_000:
            raise ValueError("image too large")
        image.verify()
    return {"name": "image.png", "data_b64": base64.b64encode(raw).decode("ascii")}


def collect(text, data_dir):
    """Only accept the unguessable output slot of this turn. Reject unrelated file links."""
    slot = CURRENT.get()
    if not slot or "![" not in text:
        return None, False
    try:
        refs = set(_references(text))
        if not refs:
            return None, False
        path = get_butler_runtime_dir(data_dir) / slot
        accepted = {target for target in refs if _matches(target, path)}
        if accepted:
            return (path, _snapshot(path)), accepted != refs
    except Exception:
        # Broken links or malformed images must never swallow the text answer.
        pass
    return None, True


def attach(delivery, output, missing, lang):
    """Freeze bytes before returning to another thread. Keep the original file on this PC."""
    if output:
        path, image = output
        diagrams = delivery.images
        remaining = MAX_IMAGE_BYTES - len(base64.b64decode(image["data_b64"]))
        delivery.images = [path]
        delivery.frozen_images = [image]
        for diagram in diagrams:
            encoded = encode_images([diagram])
            if encoded and len(base64.b64decode(encoded[0]["data_b64"])) <= remaining:
                delivery.frozen_images.append(encoded[0])
                delivery.images.append(diagram)
                break
        missing |= len(delivery.images) != 1 + len(diagrams)
    if missing:
        from core.render.wechat_fmt import chunk_wechat_text
        warning = ("An image could not be attached. Please ask me to regenerate it here."
                   if lang == "en" else "有图片没能附上，请让我在这条微信里重新生成。")
        delivery.plain_text = warning + "\n\n" + delivery.plain_text
        delivery.chunks = chunk_wechat_text(delivery.plain_text)
