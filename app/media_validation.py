"""Strict image/video upload validation and exploit scanning.

Rejects non-image/non-video uploads, polyglots, script/HTML/SVG/M3U8 payloads,
decompression bombs, and disallowed ffmpeg container formats before processing.
"""

from __future__ import annotations

import json
import os
import subprocess
import warnings
from io import BytesIO
from typing import Tuple

from PIL import Image, ImageOps, UnidentifiedImageError

MAX_IMAGE_BYTES = 15 * 1024 * 1024  # 15 MB pre-processing cap for memes/avatars
MAX_IMAGE_PIXELS = 25_000_000  # 25 MP decompression bomb ceiling
DEFAULT_MAX_CLIP_MB = 150
HARD_MAX_CLIP_MB = 250

ALLOWED_IMAGE_EXTS = frozenset({".jpg", ".jpeg", ".png", ".gif", ".webp"})
ALLOWED_VIDEO_EXTS = frozenset(
    {".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi", ".ogv", ".ogg", ".3gp", ".3g2", ".mpeg", ".mpg", ".ts"}
)

# Explicit deny list for executable / script / web / archive / playlist extensions
DANGEROUS_EXTS = frozenset(
    {
        ".php", ".phtml", ".php3", ".php4", ".php5", ".phar",
        ".html", ".htm", ".xhtml", ".shtml", ".svg", ".svgz",
        ".js", ".mjs", ".cjs", ".css", ".xml", ".xsl",
        ".sh", ".bash", ".zsh", ".csh", ".ps1", ".bat", ".cmd", ".vbs",
        ".exe", ".dll", ".so", ".dylib", ".msi", ".apk", ".dmg", ".bin", ".com", ".scr", ".elf",
        ".py", ".pyc", ".pl", ".rb", ".go", ".c", ".cpp", ".java", ".jar", ".class",
        ".jsp", ".jspx", ".asp", ".aspx", ".cfm", ".cgi",
        ".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".7z", ".rar", ".iso",
        ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".rtf",
        ".m3u", ".m3u8", ".pls", ".xspf", ".smil", ".txt", ".csv", ".json", ".yaml", ".yml", ".sql", ".db",
    }
)

ALLOWED_IMAGE_MIMES = frozenset(
    {"image/jpeg", "image/jpg", "image/pjpeg", "image/png", "image/gif", "image/webp"}
)
ALLOWED_VIDEO_MIMES = frozenset(
    {
        "video/mp4",
        "video/quicktime",
        "video/x-m4v",
        "video/webm",
        "video/x-matroska",
        "video/x-msvideo",
        "video/avi",
        "video/ogg",
        "video/3gpp",
        "video/3gpp2",
        "video/mpeg",
        "video/mp2t",
        # Some mobile browsers send empty or generic MIME for video files;
        # post-finish magic-byte + ffprobe scanning enforces real video content.
        "application/octet-stream",
    }
)

# Leading payload markers commonly found in web/script/ffmpeg-SSRF exploits
_HEADER_EXPLOIT_MARKERS = (
    b"<!doctype",
    b"<html",
    b"<script",
    b"<svg",
    b"<?php",
    b"<?xml",
    b"#extm3u",
    b"#ext-x-",
    b"#!/",
    b"mz\x90\x00",  # PE/EXE
    b"\x7felf",     # Linux ELF
    b"%pdf-",       # PDF
    b"pk\x03\x04",  # ZIP/JAR/APK/DOCX
)

_ALLOWED_FFPROBE_FORMATS = frozenset(
    {"mov", "mp4", "m4a", "3gp", "3g2", "mj2", "matroska", "webm", "avi", "ogg", "mpeg", "mpegts"}
)


def _norm_ext(filename: str) -> str:
    base = os.path.basename((filename or "").strip())
    if not base or "." not in base:
        return ""
    return os.path.splitext(base)[1].lower()


def _has_dangerous_double_ext(filename: str) -> bool:
    base = os.path.basename((filename or "").strip()).lower()
    parts = [p for p in base.split(".") if p]
    if len(parts) <= 1:
        return False
    # Reject if final extension OR any trailing inner extension is dangerous
    for p in parts[1:]:
        if f".{p}" in DANGEROUS_EXTS:
            return True
    return False


def validate_upload_metadata(
    joke_type: str,
    filename: str,
    content_type: str,
    size_bytes: int | None,
    max_clip_mb: int = DEFAULT_MAX_CLIP_MB,
) -> Tuple[bool, str]:
    """Validate declared upload metadata during tusd pre-create."""
    jt = (joke_type or "").strip().lower()
    if jt not in ("meme", "clip"):
        return False, "Invalid upload type."

    fname = (filename or "").strip()
    if "\x00" in fname or "/" in fname or "\\" in fname:
        # Allow browser paths only after basename check, reject NUL
        if "\x00" in fname:
            return False, "Invalid filename."
        fname = os.path.basename(fname)

    if _has_dangerous_double_ext(fname):
        return False, "Blocked file type."

    ext = _norm_ext(fname)
    mime = (content_type or "").split(";")[0].strip().lower()

    if size_bytes is not None:
        if size_bytes <= 0:
            return False, "Empty upload rejected."
        if jt == "meme":
            if size_bytes > MAX_IMAGE_BYTES:
                return False, f"Image exceeds maximum size ({MAX_IMAGE_BYTES // (1024 * 1024)} MB)."
        else:
            cap_mb = min(max(int(max_clip_mb or DEFAULT_MAX_CLIP_MB), 10), HARD_MAX_CLIP_MB)
            if size_bytes > cap_mb * 1024 * 1024:
                return False, f"Video exceeds maximum size ({cap_mb} MB)."

    if jt == "meme":
        if ext and ext not in ALLOWED_IMAGE_EXTS:
            return False, "Only JPG, PNG, GIF, and WebP images are allowed."
        if mime and mime not in ALLOWED_IMAGE_MIMES:
            return False, "Invalid image MIME type."
        if not ext and not mime:
            return False, "Image type could not be determined."
    else:
        if ext and ext not in ALLOWED_VIDEO_EXTS:
            return False, "Only standard video files (MP4, MOV, WebM, MKV, AVI, OGG, 3GP) are allowed."
        if mime and mime not in ALLOWED_VIDEO_MIMES:
            return False, "Invalid video MIME type."
        if not ext and not mime:
            return False, "Video type could not be determined."

    return True, ""


def _check_header_not_exploit(head: bytes) -> None:
    if not head:
        raise ValueError("Uploaded file is empty.")
    low = head.lower()
    for marker in _HEADER_EXPLOIT_MARKERS:
        if marker in low:
            raise ValueError("File rejected: suspicious or non-media header detected.")


def _matches_image_magic(head: bytes) -> bool:
    if len(head) < 12:
        return False
    if head.startswith(b"\xff\xd8\xff"):
        return True  # JPEG
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return True  # PNG
    if head.startswith((b"GIF87a", b"GIF89a")):
        return True  # GIF
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return True  # WebP
    return False


def _matches_video_magic(head: bytes) -> bool:
    if len(head) < 12:
        return False
    # ISO BMFF (MP4 / MOV / 3GP / M4V): ftyp / moov / mdat / wide / free at offset 4
    if head[4:8] in (b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip", b"pnot"):
        return True
    # EBML (WebM / Matroska)
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return True
    # AVI (RIFF....AVI )
    if head[:4] == b"RIFF" and head[8:12] == b"AVI ":
        return True
    # Ogg
    if head.startswith(b"OggS"):
        return True
    # MPEG-PS / MPEG-1/2
    if head.startswith((b"\x00\x00\x01\xba", b"\x00\x00\x01\xb3")):
        return True
    # MPEG-TS sync byte 0x47 at 0 and 188
    if len(head) >= 189 and head[0] == 0x47 and head[188] == 0x47:
        return True
    return False


def scan_image_bytes(data: bytes) -> Tuple[str, bool]:
    """Validate raw image bytes against magic bytes, exploit headers, and Pillow.

    Returns (format_name, is_animated_gif). Raises ValueError on any failure.
    """
    if not data:
        raise ValueError("Uploaded image is empty.")
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError(f"Image exceeds {MAX_IMAGE_BYTES // (1024 * 1024)} MB limit.")

    head = data[:4096]
    _check_header_not_exploit(head)
    if not _matches_image_magic(head):
        raise ValueError("File is not a valid JPG, PNG, GIF, or WebP image.")

    old_max = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(data)) as verify_img:
                fmt = (verify_img.format or "").upper()
                if fmt not in {"JPEG", "PNG", "GIF", "WEBP"}:
                    raise ValueError("Unsupported image format.")
                if verify_img.width <= 0 or verify_img.height <= 0:
                    raise ValueError("Invalid image dimensions.")
                if verify_img.width * verify_img.height > MAX_IMAGE_PIXELS:
                    raise ValueError("Image dimensions are too large.")
                verify_img.verify()

            # Second pass: decode pixel data to ensure structure is valid
            with Image.open(BytesIO(data)) as dec_img:
                fmt = (dec_img.format or "").upper()
                is_animated = fmt == "GIF" and bool(getattr(dec_img, "is_animated", False)) and getattr(dec_img, "n_frames", 1) > 1
                dec_img.load()
                if is_animated:
                    n_frames = min(int(getattr(dec_img, "n_frames", 1)), 400)
                    for idx in range(n_frames):
                        dec_img.seek(idx)
                        dec_img.load()
                return fmt, is_animated
    except ValueError:
        raise
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ValueError("Uploaded file is not a valid or safe image.") from exc
    finally:
        Image.MAX_IMAGE_PIXELS = old_max


def scan_image_file(path: str) -> Tuple[str, bool]:
    """Validate an image file on disk."""
    size = os.path.getsize(path)
    if size <= 0 or size > MAX_IMAGE_BYTES:
        raise ValueError(f"Image must be between 1 byte and {MAX_IMAGE_BYTES // (1024 * 1024)} MB.")
    with open(path, "rb") as f:
        data = f.read(MAX_IMAGE_BYTES + 1)
    return scan_image_bytes(data)


def sanitize_animated_gif(data: bytes, max_bytes: int = 8 * 1024 * 1024) -> bytes:
    """Re-encode an animated GIF through Pillow to strip comments/trailing polyglot payloads."""
    if len(data) > max_bytes:
        raise ValueError("Animated GIF is too large.")
    old_max = Image.MAX_IMAGE_PIXELS
    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(data)) as im:
                n_frames = int(getattr(im, "n_frames", 1))
                if n_frames > 300:
                    raise ValueError("Animated GIF has too many frames (max 300).")
                frames = []
                durations = []
                loop = int(im.info.get("loop", 0) or 0)
                for i in range(n_frames):
                    im.seek(i)
                    frame = im.convert("RGBA")
                    frame.thumbnail((1024, 1024))
                    frames.append(frame.convert("P", palette=Image.ADAPTIVE))
                    durations.append(int(im.info.get("duration", 100) or 100))
                out = BytesIO()
                frames[0].save(
                    out,
                    format="GIF",
                    save_all=True,
                    append_images=frames[1:],
                    duration=durations,
                    loop=loop,
                    optimize=True,
                )
                return out.getvalue()
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("Animated GIF could not be safely processed.") from exc
    finally:
        Image.MAX_IMAGE_PIXELS = old_max


def sanitize_profile_picture(file_storage) -> bytes:
    """Validate and re-encode a profile avatar upload to clean JPEG bytes (no EXIF)."""
    raw = file_storage.stream.read(MAX_IMAGE_BYTES + 1)
    scan_image_bytes(raw)
    with Image.open(BytesIO(raw)) as im:
        im = ImageOps.exif_transpose(im)
        im = im.convert("RGB")
        im.thumbnail((512, 512))
        out = BytesIO()
        im.save(out, format="JPEG", quality=85, optimize=True)
        return out.getvalue()


def scan_video_file(path: str, max_mb: int = DEFAULT_MAX_CLIP_MB) -> dict:
    """Validate a video file via magic bytes, exploit header checks, and ffprobe."""
    size = os.path.getsize(path)
    cap_mb = min(max(int(max_mb or DEFAULT_MAX_CLIP_MB), 10), HARD_MAX_CLIP_MB)
    if size <= 0 or size > cap_mb * 1024 * 1024:
        raise ValueError(f"Video must be between 1 byte and {cap_mb} MB.")

    with open(path, "rb") as f:
        head = f.read(4096)

    _check_header_not_exploit(head)
    # Block playlist/SSRF URI schemes in header (classic ffmpeg HLS exploit vector)
    low_head = head.lower()
    if b"file://" in low_head or b"http://" in low_head or b"https://" in low_head:
        if not _matches_video_magic(head):
            raise ValueError("Video rejected: suspicious URI payload in file header.")
    if not _matches_video_magic(head):
        raise ValueError("File is not a valid MP4, MOV, WebM, MKV, AVI, OGG, or MPEG video.")

    cmd = [
        "ffprobe",
        "-protocol_whitelist", "file,pipe",
        "-v", "error",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        path,
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=20, check=True)
        info = json.loads(res.stdout or "{}")
    except subprocess.TimeoutExpired as exc:
        raise ValueError("Video inspection timed out.") from exc
    except Exception as exc:
        raise ValueError("Uploaded file is not a valid video.") from exc

    fmt = info.get("format") or {}
    fmt_names = {
        tok.strip().lower()
        for tok in str(fmt.get("format_name") or "").split(",")
        if tok.strip()
    }
    if not fmt_names or not (fmt_names & _ALLOWED_FFPROBE_FORMATS):
        raise ValueError(f"Disallowed video container format: {fmt.get('format_name') or 'unknown'}")

    # Explicitly reject playlist/concat/network demuxers
    if fmt_names & {"hls", "applehttp", "concat", "tty", "bin", "image2", "pipe", "rtp", "rtsp"}:
        raise ValueError("Disallowed video container format.")

    streams = info.get("streams") or []
    video_streams = [s for s in streams if s.get("codec_type") == "video"]
    if not video_streams:
        raise ValueError("Uploaded file contains no valid video stream.")

    vs = video_streams[0]
    width = int(vs.get("width") or 0)
    height = int(vs.get("height") or 0)
    if width <= 0 or height <= 0 or width > 7680 or height > 4320:
        raise ValueError("Invalid video resolution.")

    return {
        "format_name": fmt.get("format_name"),
        "width": width,
        "height": height,
        "duration": fmt.get("duration"),
    }
