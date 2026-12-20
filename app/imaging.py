"""Decode any image format into a JPEG preview, and read/write standard keyword tags.

Tags are stored in the standard places photo software reads:
  * XMP  dc:subject   (Lightroom, Bridge, digiKam, darktable, Apple/Google Photos imports)
  * IPTC Keywords     (older tools; only for formats that carry IPTC, e.g. JPEG/TIFF/PSD)
For formats exiftool cannot write into (BMP, ICO, TGA, SVG, ...), tags go into an
XMP sidecar file next to the image (photo.bmp -> photo.xmp), the usual convention.

Bird counts go in the caption (XMP dc:description, plus IPTC Caption-Abstract) as one
line, "Birds: 10 Wood Sandpiper, 1 Grey Heron"; any other caption text is kept.
"""

from __future__ import annotations

import io
import math
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from PIL import Image, ImageOps

try:  # HEIC / HEIF (iPhone photos)
    from pillow_heif import register_heif_opener

    register_heif_opener()
except ImportError:  # pragma: no cover
    pass

try:  # JPEG XL
    import pillow_jxl  # noqa: F401
except ImportError:  # pragma: no cover
    pass

Image.MAX_IMAGE_PIXELS = 400_000_000  # big panoramas are fine, decompression bombs are not

# Claude Opus 4.7 and later process images up to 2576 px on the long edge and 4784
# visual tokens (one token per 28x28 tile). We make the preview exactly the size Claude
# would resize to, so Claude sees it unchanged and the pixel coordinates it returns for
# bounding boxes are coordinates in our preview.
CLAUDE_MAX_EDGE = 2576
CLAUDE_MAX_TOKENS = 4784


def claude_size(width: int, height: int, max_edge: int = CLAUDE_MAX_EDGE,
                max_tokens: int = CLAUDE_MAX_TOKENS) -> tuple[int, int]:
    """The largest aspect-preserving size Claude processes an image at without resizing it."""
    def fits(w: int, h: int) -> bool:
        return (math.ceil(w / 28) * 28 <= max_edge and math.ceil(h / 28) * 28 <= max_edge
                and math.ceil(w / 28) * math.ceil(h / 28) <= max_tokens)

    if fits(width, height):
        return width, height
    if height > width:
        h, w = claude_size(height, width, max_edge, max_tokens)
        return w, h
    aspect = width / height
    lo, hi = 1, width  # lo always fits; hi never fits
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if fits(mid, max(round(mid / aspect), 1)):
            lo = mid
        else:
            hi = mid
    return lo, max(round(lo / aspect), 1)

# Extensions exiftool can embed XMP into (subset of `exiftool -listwf` relevant to images).
EXIFTOOL_WRITABLE = {
    "jpg", "jpeg", "jpe", "jpf", "jpx", "jp2", "j2k", "jph", "jpm", "jxl", "png", "apng",
    "gif", "webp", "tif", "tiff", "heic", "heif", "hif", "avif", "psd", "psb", "dng",
    "cr2", "cr3", "crw", "nef", "nrw", "arw", "sr2", "orf", "rw2", "raf", "pef", "srw",
    "erf", "mef", "mos", "mrw", "x3f", "iiq", "3fr", "raw", "rwl", "gpr", "jxr", "hdp",
    "wdp", "mpo", "jng", "mng", "pbm", "pgm", "ppm", "eps", "ai", "flif",
}
# Formats that also carry legacy IPTC Keywords.
IPTC_CAPABLE = {"jpg", "jpeg", "jpe", "tif", "tiff", "psd", "psb", "dng"}

RAW_EXTENSIONS = {
    "dng", "cr2", "cr3", "crw", "nef", "nrw", "arw", "srf", "sr2", "orf", "rw2", "raf",
    "pef", "srw", "erf", "mef", "mos", "mrw", "x3f", "iiq", "3fr", "raw", "rwl", "kdc", "dcr",
}


class NotAnImage(Exception):
    pass


FULL_MAX_EDGE = 8000  # the zoomable full-resolution view


def _finish(img: Image.Image, full: bool = False) -> bytes:
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA", "P", "PA"):
        img = img.convert("RGBA")
        bg = Image.new("RGB", img.size, (255, 255, 255))
        bg.paste(img, mask=img.split()[-1])
        img = bg
    elif img.mode != "RGB":
        img = img.convert("RGB")
    if full:
        img.thumbnail((FULL_MAX_EDGE, FULL_MAX_EDGE), Image.LANCZOS)
    else:
        size = claude_size(*img.size)
        if size != img.size:
            img = img.resize(size, Image.LANCZOS)
    out = io.BytesIO()
    img.save(out, "JPEG", quality=90 if full else 88, optimize=not full)
    return out.getvalue()


def _via_pillow(path: Path, full: bool = False) -> bytes:
    with Image.open(path) as img:
        img.seek(0)  # first frame of GIF / multi-page TIFF / ICO
        img.load()
        return _finish(img, full)


def _via_rawpy(path: Path, full: bool = False) -> bytes:
    import rawpy

    with rawpy.imread(str(path)) as raw:
        try:
            thumb = raw.extract_thumb()
            if thumb.format == rawpy.ThumbFormat.JPEG:
                with Image.open(io.BytesIO(thumb.data)) as img:
                    img.load()
                    return _finish(img, full)
        except (rawpy.LibRawNoThumbnailError, rawpy.LibRawUnsupportedThumbnailError):
            pass
        rgb = raw.postprocess(use_camera_wb=True, half_size=not full)
    return _finish(Image.fromarray(rgb), full)


def _via_exiftool_preview(path: Path, full: bool = False) -> bytes:
    for tag in ("JpgFromRaw", "PreviewImage", "ThumbnailImage"):
        res = subprocess.run(
            ["exiftool", "-b", f"-{tag}", str(path)], capture_output=True, timeout=60
        )
        if res.returncode == 0 and len(res.stdout) > 1000:
            with Image.open(io.BytesIO(res.stdout)) as img:
                img.load()
                return _finish(img, full)
    raise NotAnImage("no embedded preview")


def _via_imagemagick(path: Path, full: bool = False) -> bytes:
    exe = shutil.which("magick") or shutil.which("convert")
    if not exe:
        raise NotAnImage("ImageMagick not installed")
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "out.png"
        res = subprocess.run(
            [exe, f"{path}[0]", "-auto-orient", str(out)], capture_output=True, timeout=120
        )
        if res.returncode != 0 or not out.exists():
            raise NotAnImage(res.stderr.decode(errors="replace")[:300])
        with Image.open(out) as img:
            img.load()
            return _finish(img, full)


def make_preview(path: Path, full: bool = False) -> bytes:
    """Return a JPEG of any image file, or raise NotAnImage. The default size is exactly
    what Claude processes; `full` keeps the full resolution (up to FULL_MAX_EDGE) for zooming."""
    ext = path.suffix.lower().lstrip(".")
    chain = [_via_pillow, _via_rawpy, _via_exiftool_preview, _via_imagemagick]
    if ext in RAW_EXTENSIONS:  # Pillow would read only the tiny TIFF thumbnail of many RAWs
        chain = [_via_rawpy, _via_exiftool_preview, _via_pillow, _via_imagemagick]
    errors = []
    for fn in chain:
        try:
            return fn(path, full)
        except Exception as e:  # each decoder fails in its own way; try the next one
            errors.append(f"{fn.__name__}: {e}")
    raise NotAnImage("; ".join(errors))


# ---------------------------------------------------------------- tags (metadata)


def sidecar_path(path: Path) -> Path:
    return path.with_suffix(".xmp")


def embeds_tags(path: Path) -> bool:
    return path.suffix.lower().lstrip(".") in EXIFTOOL_WRITABLE


def read_tags(path: Path) -> list[str]:
    """Keywords already on the image (embedded XMP/IPTC, or its sidecar)."""
    target = path if embeds_tags(path) else sidecar_path(path)
    if not target.exists():
        return []
    res = subprocess.run(
        ["exiftool", "-j", "-XMP-dc:Subject", "-IPTC:Keywords", str(target)],
        capture_output=True, timeout=60,
    )
    if res.returncode != 0:
        return []
    try:
        data = json.loads(res.stdout)[0]
    except (ValueError, IndexError):
        return []
    tags: list[str] = []
    for key in ("Subject", "Keywords"):
        val = data.get(key)
        if val is None:
            continue
        for t in val if isinstance(val, list) else [val]:
            t = str(t).strip()
            if t and t.lower() not in {x.lower() for x in tags}:
                tags.append(t)
    return tags


COUNTS_PREFIX = "Birds: "
_COUNT_ITEM = re.compile(r"^\s*(\d+)\s+(.+?)\s*$")


def read_caption(path: Path) -> str:
    target = path if embeds_tags(path) else sidecar_path(path)
    if not target.exists():
        return ""
    res = subprocess.run(
        ["exiftool", "-j", "-XMP-dc:Description", "-IPTC:Caption-Abstract", str(target)],
        capture_output=True, timeout=60,
    )
    try:
        data = json.loads(res.stdout)[0] if res.returncode == 0 else {}
    except (ValueError, IndexError):
        data = {}
    val = data.get("Description") or data.get("Caption-Abstract") or ""
    return str(val) if not isinstance(val, list) else str(val[0] if val else "")


def parse_counts(caption: str) -> dict[str, int]:
    """{"Wood Sandpiper": 10, ...} from the caption's "Birds: ..." line."""
    for line in caption.splitlines():
        if line.startswith(COUNTS_PREFIX):
            out = {}
            for item in line[len(COUNTS_PREFIX):].split(","):
                m = _COUNT_ITEM.match(item)
                if m:
                    out[m.group(2)] = int(m.group(1))
            return out
    return {}


def caption_with_counts(caption: str, counts: dict[str, int]) -> str:
    """The caption with its "Birds: ..." line replaced (added, or removed when no counts)."""
    lines = [l for l in caption.splitlines() if not l.startswith(COUNTS_PREFIX)]
    if counts:
        lines.append(COUNTS_PREFIX + ", ".join(f"{n} {name}" for name, n in counts.items()))
    return "\n".join(lines).strip()


def write_tags(path: Path, tags: list[str], caption: str | None = None) -> dict:
    """Replace the image's keyword list with `tags` (and its caption, unless None).
    Returns where they were written."""
    ext = path.suffix.lower().lstrip(".")
    embedded = embeds_tags(path)
    target = path if embedded else sidecar_path(path)

    fields = ["XMP-dc:Subject"]
    if embedded and ext in IPTC_CAPABLE:
        fields.append("IPTC:Keywords")
    args = ["exiftool", "-overwrite_original", "-m", "-charset", "iptc=UTF8"]
    if "IPTC:Keywords" in fields:
        args.append("-IPTC:CodedCharacterSet=UTF8")
    # Repeated `-TAG=value` replaces a list tag with exactly these values;
    # a lone `-TAG=` clears it. (`-TAG=` followed by `-TAG+=` would append instead.)
    for field in fields:
        if tags:
            args += [f"-{field}={t}" for t in tags]
        else:
            args.append(f"-{field}=")
    if caption is not None:
        args.append(f"-XMP-dc:Description={caption}")
        if "IPTC:Keywords" in fields:
            args.append(f"-IPTC:Caption-Abstract={caption[:2000]}")

    if not embedded and not target.exists():
        # exiftool creates a fresh XMP sidecar when the target ends in .xmp
        args = [a for a in args if a != "-overwrite_original"]
    args.append(str(target))

    res = subprocess.run(args, capture_output=True, timeout=120)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.decode(errors="replace").strip() or "exiftool failed")
    return {"fields": fields, "location": "embedded" if embedded else "sidecar", "file": target.name}
