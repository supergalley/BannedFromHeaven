"""
Resumable upload processor & pre-create auth webhook for tusd v2.

Runs in the internal processor container (not publicly exposed).
tusd calls /hooks/tusd on pre-create (auth + metadata/size/type gate)
and post-finish (magic-byte/ffprobe/Pillow exploit scan + transcode + finalize).
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any, Dict, Tuple

from flask import jsonify, request
from werkzeug.datastructures import FileStorage

from . import create_app
from .media_validation import (
    DEFAULT_MAX_CLIP_MB,
    scan_image_file,
    scan_video_file,
    validate_upload_metadata,
)
from .routes import process_clip_video, process_meme_image

app = create_app()


def _extract_event(payload: Dict[str, Any]) -> Tuple[str, str, int | None, Dict[str, str]]:
    """Extract (hook_type, upload_id, upload_size, metadata) from a tusd v2 hook payload."""
    hook_type = str(payload.get("Type") or payload.get("type") or "").strip().lower()
    ev = payload.get("Event") or payload.get("event") or payload
    up = (
        ev.get("Upload")
        or ev.get("upload")
        or payload.get("Upload")
        or payload.get("upload")
        or {}
    )
    upload_id = str(up.get("ID") or up.get("Id") or up.get("id") or "").strip()

    raw_size = up.get("Size")
    size_bytes: int | None = None
    if raw_size is not None and str(raw_size).strip() != "":
        try:
            size_bytes = int(raw_size)
        except (TypeError, ValueError):
            size_bytes = None

    md = up.get("MetaData") or up.get("Metadata") or up.get("metadata") or {}
    if not isinstance(md, dict):
        md = {}
    md_clean = {str(k): str(v) for k, v in md.items()}
    return hook_type, upload_id, size_bytes, md_clean


def _internal_post(path: str, payload: Dict[str, Any], timeout: int = 30) -> Tuple[int, str]:
    base = (os.environ.get("FLASK_INTERNAL_URL") or "http://bannedfromheaven:8000").rstrip("/")
    url = f"{base}{path}"
    secret = (os.environ.get("UPLOADS_SHARED_SECRET") or "").strip()
    if not secret:
        return 500, "UPLOADS_SHARED_SECRET not set"

    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", "X-BFH-Uploads-Secret": secret},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            text = resp.read().decode("utf-8", errors="replace")
            return resp.getcode(), text
    except urllib.error.HTTPError as e:
        try:
            text = e.read().decode("utf-8", errors="replace")
        except Exception:
            text = str(e)
        return e.code, text
    except Exception as e:
        return 502, f"Internal call failed: {e}"


def _verify_token(token: str, joke_type: str, *, allow_longer_age: bool = False) -> Tuple[bool, int, str, Dict[str, Any]]:
    if not token:
        return False, 401, "Authentication token required.", {}
    code, text = _internal_post(
        "/api/uploads/verify-token",
        {"token": token, "joke_type": joke_type, "allow_longer_age": bool(allow_longer_age)},
        timeout=10,
    )
    try:
        data = json.loads(text) if text else {}
    except Exception:
        data = {}
    if 200 <= code < 300 and data.get("ok"):
        return True, 200, "", data
    err = data.get("error") or f"Unauthorized upload ({code})"
    status = code if 400 <= code < 500 else 403
    return False, status, str(err), data


def _tusd_reject(status_code: int, message: str):
    """Return a tusd v2 HookResponse rejecting the upload before/during processing."""
    return (
        jsonify(
            {
                "RejectUpload": True,
                "HTTPResponse": {
                    "StatusCode": int(status_code),
                    "Body": str(message),
                    "Header": {"Content-Type": "text/plain; charset=utf-8"},
                },
            }
        ),
        200,
    )


def _cleanup_tusd_files(upload_path: str) -> None:
    for p in (upload_path, upload_path + ".info"):
        try:
            if os.path.exists(p):
                os.remove(p)
        except OSError:
            pass


def _cleanup_generated_media(
    image_filename: str | None = None,
    video_filename: str | None = None,
    video_thumb: str | None = None,
) -> None:
    pairs = (
        (image_filename, app.config.get("UPLOAD_FOLDER")),
        (video_filename, app.config.get("CLIPS_FOLDER")),
        (video_thumb, app.config.get("CLIP_THUMBS_FOLDER")),
    )
    for fname, folder in pairs:
        if not fname or not folder:
            continue
        p = os.path.join(folder, os.path.basename(fname))
        try:
            if os.path.isfile(p):
                os.remove(p)
        except OSError:
            pass


def _handle_pre_create(size_bytes: int | None, md: Dict[str, str]):
    joke_type = (md.get("joke_type") or "").strip().lower()
    token = (md.get("token") or "").strip()
    filename = (md.get("filename") or "").strip()
    content_type = (md.get("content_type") or "").strip()

    if joke_type not in ("meme", "clip"):
        return _tusd_reject(400, "Invalid upload type.")

    ok, status, err, info = _verify_token(token, joke_type, allow_longer_age=False)
    if not ok:
        return _tusd_reject(status, err)

    max_clip_mb = int(info.get("max_clip_size_mb") or os.environ.get("MAX_CLIP_SIZE", str(DEFAULT_MAX_CLIP_MB)) or DEFAULT_MAX_CLIP_MB)
    valid, reason = validate_upload_metadata(
        joke_type=joke_type,
        filename=filename,
        content_type=content_type,
        size_bytes=size_bytes,
        max_clip_mb=max_clip_mb,
    )
    if not valid:
        return _tusd_reject(400, reason)

    return jsonify({}), 200


@app.route("/hooks/tusd", methods=["POST"])
def tusd_hook():
    payload = request.get_json(silent=True) or {}
    hook_type, upload_id, size_bytes, md = _extract_event(payload)

    # Gate 1: pre-create (runs BEFORE tusd writes any bytes)
    if hook_type == "pre-create":
        return _handle_pre_create(size_bytes, md)

    # Only process post-finish (ignore any other event safely)
    if hook_type and hook_type != "post-finish":
        return jsonify({}), 200

    if not upload_id:
        return jsonify(ok=False, error="Missing upload id"), 400

    tusd_dir = (os.environ.get("TUSD_DIR") or "/tusd").rstrip("/")
    safe_id = os.path.basename(upload_id)
    upload_path = os.path.join(tusd_dir, safe_id)

    joke_type = (md.get("joke_type") or "").strip().lower()
    token = (md.get("token") or "").strip()
    category_id = (md.get("category_id") or "").strip()
    subcategory_id = (md.get("subcategory_id") or "").strip()
    body_format = md.get("body_format") or ""
    body_text = (md.get("body") or "").strip()
    salute_to = (md.get("salute_to") or "").strip()
    as_draft = (md.get("as_draft") or "").strip().lower() in ("1", "true", "yes", "on")
    draft_id = (md.get("draft_id") or "").strip()
    original_filename = (md.get("filename") or "upload.bin").strip() or "upload.bin"
    content_type = (md.get("content_type") or "").strip() or None

    image_filename: str | None = None
    video_filename: str | None = None
    video_thumb: str | None = None

    try:
        if not os.path.isfile(upload_path):
            return jsonify(ok=False, error=f"Upload file not found: {safe_id}"), 404

        if joke_type not in ("meme", "clip"):
            return jsonify(ok=False, error="Invalid joke_type"), 400

        # Re-verify auth token BEFORE scanning or transcoding
        ok, status, err, info = _verify_token(token, joke_type, allow_longer_age=True)
        if not ok:
            return jsonify(ok=False, error=err), status

        max_clip_mb = int(
            info.get("max_clip_size_mb")
            or os.environ.get("MAX_CLIP_SIZE", str(DEFAULT_MAX_CLIP_MB))
            or DEFAULT_MAX_CLIP_MB
        )

        # Strict exploit & magic-byte / Pillow / ffprobe scan BEFORE processing
        try:
            if joke_type == "meme":
                scan_image_file(upload_path)
            else:
                scan_video_file(upload_path, max_mb=max_clip_mb)
        except ValueError as exc:
            app.logger.warning("Rejected uploaded file %s (%s): %s", safe_id, joke_type, exc)
            return jsonify(ok=False, error=str(exc)), 400

        with open(upload_path, "rb") as f:
            fs = FileStorage(
                stream=f, filename=original_filename, content_type=content_type
            )
            if joke_type == "meme":
                image_filename = process_meme_image(fs)
                finalize_payload: Dict[str, Any] = {
                    "token": token,
                    "joke_type": "meme",
                    "category_id": category_id,
                    "subcategory_id": subcategory_id,
                    "body": body_text,
                    "body_format": body_format,
                    "image_filename": image_filename,
                    "salute_to": salute_to,
                }
            else:
                video_filename, video_thumb, video_duration, video_size = (
                    process_clip_video(fs)
                )
                finalize_payload = {
                    "token": token,
                    "joke_type": "clip",
                    "category_id": category_id,
                    "subcategory_id": subcategory_id,
                    "body": body_text,
                    "body_format": body_format,
                    "salute_to": salute_to,
                    "video_filename": video_filename,
                    "video_thumb": video_thumb,
                    "video_duration": video_duration,
                    "video_size": video_size,
                }
            if as_draft:
                finalize_payload["as_draft"] = "1"
            if draft_id:
                finalize_payload["draft_id"] = draft_id

        code, resp_text = _internal_post("/api/uploads/finalize", finalize_payload, timeout=30)
        if code < 200 or code >= 300:
            # Never leave orphaned processed media in public folders on finalize failure
            _cleanup_generated_media(image_filename, video_filename, video_thumb)
            return jsonify(ok=False, error=resp_text, status=code), 502

        return jsonify(ok=True, finalize_status=code), 200
    except ValueError as exc:
        _cleanup_generated_media(image_filename, video_filename, video_thumb)
        return jsonify(ok=False, error=str(exc)), 400
    except Exception as exc:
        _cleanup_generated_media(image_filename, video_filename, video_thumb)
        app.logger.exception("Unhandled error in tusd_hook for %s", safe_id)
        return jsonify(ok=False, error=str(exc)), 500
    finally:
        # Always clean up raw tusd temp upload so files never linger in /tusd
        _cleanup_tusd_files(upload_path)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080)
