"""Image validation, storage and masked rendering.

Storage layout
--------------
``data/images/pages/<page_no>.png``  the single persistent image per page
``data/tmp/<name>/render-*.png``     transient render output, never served

Exactly one *persistent* image exists per page.  The upload is stored there;
the first render masks that file in place (atomic ``os.replace``).  A
supplementary redaction re-renders by painting on top of the already-masked
image -- blackening is monotonic, so this produces exactly what masking the
original would -- and again replaces the one file.  The scratch copy under
``tmp/`` is the only extra image during generation and is gone as soon as the
replacement lands or the render fails.
"""

from __future__ import annotations

import hashlib
import io
import os
import shutil
import tempfile

from PIL import Image, ImageDraw, UnidentifiedImageError

MAX_SIDE = 4096
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class ImageValidationError(ValueError):
    pass


class RenderError(RuntimeError):
    pass


def validate_png_bytes(raw: bytes) -> tuple[int, int, str]:
    """Validate an uploaded 8-bit RGB PNG and return (w, h, sha256).

    Palette, grayscale and alpha modes are rejected: their decoding is lossy
    or ambiguous in ways that would make rectangular masking and bounding-box
    redaction hard to reason about.
    """
    if not raw:
        raise ImageValidationError("empty upload")
    if not raw.startswith(PNG_SIGNATURE):
        raise ImageValidationError("not a PNG file")
    try:
        with Image.open(io.BytesIO(raw)) as im:
            fmt, mode = im.format, im.mode
            width, height = im.size
            im.load()
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise ImageValidationError("unreadable image: %s" % exc) from exc
    if fmt != "PNG":
        raise ImageValidationError("image must be PNG (got %s)" % fmt)
    if mode != "RGB":
        raise ImageValidationError("image must be 8-bit RGB PNG (got mode %s)" % mode)
    if not (1 <= width <= MAX_SIDE and 1 <= height <= MAX_SIDE):
        raise ImageValidationError(
            "image sides must be 1..%d px (got %dx%d)" % (MAX_SIDE, width, height)
        )
    return width, height, hashlib.sha256(raw).hexdigest()


def render_masked(source_png: bytes, redactions: list[dict]) -> bytes:
    """Return a PNG with every redaction rectangle painted solid black."""
    if not source_png:
        raise RenderError("source image missing")
    try:
        with Image.open(io.BytesIO(source_png)) as im:
            im.load()
            canvas = im.convert("RGB")
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise RenderError("source image unreadable: %s" % exc) from exc

    width, height = canvas.size
    draw = ImageDraw.Draw(canvas)
    for rect in redactions:
        x0 = min(max(float(rect["x0"]), 0.0), float(width))
        y0 = min(max(float(rect["y0"]), 0.0), float(height))
        x1 = min(max(float(rect["x1"]), 0.0), float(width))
        y1 = min(max(float(rect["y1"]), 0.0), float(height))
        if x1 <= x0 or y1 <= y0:
            continue
        # PIL rectangle bounds are inclusive; paint the pixel range covered by
        # the half-open [x0, x1) x [y0, y1) box.
        draw.rectangle([int(x0), int(y0), int(x1) - 1, int(y1) - 1], fill=(0, 0, 0))

    out = io.BytesIO()
    canvas.save(out, format="PNG")
    return out.getvalue()


def rel_path_for_page(page_no: int) -> str:
    return "pages/%06d.png" % page_no


class ImageStore:
    """Owns the filesystem side of page images."""

    def __init__(self, root: str):
        self.root = os.path.abspath(root)
        self.images = os.path.join(self.root, "images")
        self.tmp = os.path.join(self.root, "tmp")
        os.makedirs(self.images, exist_ok=True)
        os.makedirs(self.tmp, exist_ok=True)

    # -- paths --------------------------------------------------------
    def path(self, rel_path: str) -> str:
        return os.path.join(self.images, rel_path)

    def tmp_dir(self, rel_path: str) -> str:
        safe = rel_path.replace("/", "_").replace("\\", "_")
        return os.path.join(self.tmp, safe)

    # -- I/O ----------------------------------------------------------
    def stage(self, raw: bytes) -> str:
        """Write an upload to scratch so it can be promoted under the DB lock."""
        fd, tmp = tempfile.mkstemp(dir=self.tmp, prefix="upload-", suffix=".png")
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        return tmp

    def promote(self, staged: str, rel_path: str) -> None:
        """Move a staged upload into place as the page's single image."""
        dst = self.path(rel_path)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        os.replace(staged, dst)

    def discard_staged(self, staged: str) -> None:
        _unlink(staged)

    def store_upload(self, rel_path: str, raw: bytes) -> None:
        """Persist an upload as the page's single image (atomic replace).

        Used to restore a previous image after a failed transaction; the
        scratch copy lives under ``tmp/`` so the image directory never holds
        more than the one file.
        """
        dst = self.path(rel_path)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        self._atomic_write(self.tmp_dir(rel_path), "restore", raw, dst)

    def read(self, rel_path: str) -> bytes:
        with open(self.path(rel_path), "rb") as fh:
            return fh.read()

    def exists(self, rel_path: str) -> bool:
        return bool(rel_path) and os.path.isfile(self.path(rel_path))

    def write_render(self, rel_path: str, data: bytes) -> None:
        """Atomically replace the persistent image with a fresh render."""
        dst = self.path(rel_path)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        self._atomic_write(self.tmp_dir(rel_path), "render", data, dst)

    def remove(self, rel_path: str) -> None:
        _unlink(self.path(rel_path))
        shutil.rmtree(self.tmp_dir(rel_path), ignore_errors=True)

    def cleanup_tmp(self) -> None:
        """Remove scratch files left behind by a crashed process."""
        for name in os.listdir(self.tmp):
            path = os.path.join(self.tmp, name)
            if os.path.isdir(path):
                shutil.rmtree(path, ignore_errors=True)
            else:
                _unlink(path)

    @staticmethod
    def _atomic_write(tmp_dir: str, prefix: str, data: bytes, dst: str) -> None:
        os.makedirs(tmp_dir, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=tmp_dir, prefix=prefix + "-", suffix=".png")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, dst)
        finally:
            _unlink(tmp)
            # Remove the scratch directory once it is empty, so a successful
            # render leaves no second copy of the image behind.
            try:
                os.rmdir(tmp_dir)
            except OSError:
                pass


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    except OSError:
        pass
