"""Static image serving, with resized copies of bean images made on request.

The original ``<roaster>/<YYYYMMDD>/<bean>.png`` is also available as
``<roaster>/<YYYYMMDD>/<bean>.w<width>.webp`` for each width in ``WIDTHS``. The
first request for a width creates the file next to the original; after that it
is served like any other static file. Resized copies can be deleted at any time.
"""

import io
import logging
import os
import re
from pathlib import Path

import anyio
from PIL import Image, ImageOps
from starlette.exceptions import HTTPException
from starlette.responses import RedirectResponse, Response
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

logger = logging.getLogger(__name__)

# Keep in sync with `beanImageWidths` in frontend/src/lib/utils/cfImage.ts. The
# list is fixed so that requests for arbitrary widths can't fill the disk.
WIDTHS = (200, 400, 800, 1200, 1600)
WEBP_QUALITY = 82
# The largest bean image so far is 32 MP; decoding takes 3-4 bytes per pixel.
MAX_SOURCE_PIXELS = 60_000_000

_RESIZED_PATH = re.compile(r"(?P<source>[^/]+/\d{8}/[^/]+)\.w(?P<width>\d{3,4})\.webp")


class CacheControlledStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "public, max-age=360000"
        return response


class BeanImageStaticFiles(CacheControlledStaticFiles):
    """Serves roaster data, creating resized bean images that don't exist yet."""

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        # One conversion at a time per worker process, so that a page of new
        # images doesn't take the CPU away from the API.
        self._limiter = anyio.CapacityLimiter(1)

    async def get_response(self, path: str, scope: Scope) -> Response:
        match = _RESIZED_PATH.fullmatch(path)
        if not match or int(match["width"]) not in WIDTHS:
            return await super().get_response(path, scope)

        try:
            response = await super().get_response(path, scope)
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
            # lookup_path rejects paths outside the directory
            source, source_stat = self.lookup_path(f"{match['source']}.png")
            if source_stat is None:
                raise
            try:
                data = await anyio.to_thread.run_sync(
                    _create_resized, Path(source), int(match["width"]), limiter=self._limiter
                )
            except Exception as error:
                logger.warning("Could not resize %s: %s", source, error)
                # Relative, because nginx serves this app under a path prefix.
                return RedirectResponse(Path(source).name, headers={"Cache-Control": "public, max-age=300"})
            response = Response(data, headers={"Cache-Control": "public, max-age=360000"})

        if response.status_code != 304:
            # Not every system's MIME table knows .webp
            response.headers["Content-Type"] = "image/webp"
        return response


def _create_resized(source: Path, width: int) -> bytes:
    """Return the resized image, saving it next to ``source`` if possible."""
    target = source.with_name(f"{source.stem}.w{width}.webp")
    if target.exists():  # created while this request waited for its turn
        return target.read_bytes()

    data = resize_to_webp(source, width)
    # Write then rename, so other requests never see a half-written file.
    temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        temporary.write_bytes(data)
        temporary.replace(target)
    except OSError as error:
        # e.g. disk full or no write permission: still serve the image
        logger.warning("Could not save %s: %s", target, error)
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
    return data


def resize_to_webp(source: Path, width: int) -> bytes:
    """Scale an image down to ``width`` (never up) and encode it as WebP."""
    with Image.open(source) as image:
        if image.width * image.height > MAX_SOURCE_PIXELS:
            raise ValueError(f"image too large: {image.width}x{image.height}")

        # Profiles of other modes (e.g. CMYK) don't apply after the conversion to RGB.
        icc_profile = image.info.get("icc_profile") if image.mode in ("RGB", "RGBA", "P") else None
        target_mode = "RGBA" if image.has_transparency_data else "RGB"
        # JPEGs are converted last: thumbnail() can then decode them at reduced
        # size, which is much faster. Other modes (palette, 1-bit) scale badly.
        if image.format != "JPEG" and image.mode != target_mode:
            image = image.convert(target_mode)

        # EXIF orientations 5-8 turn the image on its side when displayed.
        sideways = image.getexif().get(0x0112, 1) in (5, 6, 7, 8)
        box = (image.width, width) if sideways else (width, image.height)
        image.thumbnail(box, Image.Resampling.LANCZOS, reducing_gap=2.0)
        image = ImageOps.exif_transpose(image)
        if image.mode != target_mode:
            image = image.convert(target_mode)

        output = io.BytesIO()
        image.save(output, "WEBP", quality=WEBP_QUALITY, method=4, icc_profile=icc_profile)
        return output.getvalue()
