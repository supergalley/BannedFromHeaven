"""Media lifecycle management for quarantined, restored, deleted, and rejected jokes.

Quarantined media is moved out of the public nginx directories (/uploads, /clips,
/clip_thumbs) into a non-public quarantine directory (/jokes/data/quarantine/{kind})
and moved back on restore. Permanent deletes and rejections unlink media files from
both live and quarantine directories (unless still referenced by another record).
"""

from __future__ import annotations

import os
import shutil
from typing import Iterable

from flask import current_app

MEDIA_KINDS = ("uploads", "clips", "clip_thumbs")


def _live_folder_for(kind: str) -> str:
    if kind == "uploads":
        return current_app.config["UPLOAD_FOLDER"]
    if kind == "clips":
        return current_app.config["CLIPS_FOLDER"]
    if kind == "clip_thumbs":
        return current_app.config["CLIP_THUMBS_FOLDER"]
    raise ValueError(f"Unknown media kind: {kind}")


def quarantine_folder_for(kind: str) -> str:
    if kind not in MEDIA_KINDS:
        raise ValueError(f"Unknown media kind: {kind}")
    base = current_app.config.get("QUARANTINE_FOLDER") or "/jokes/data/quarantine"
    path = os.path.join(base, kind)
    os.makedirs(path, exist_ok=True)
    return path


def _safe_name(filename: str | None) -> str | None:
    if not filename:
        return None
    clean = os.path.basename(str(filename).strip())
    if not clean or clean in (".", ".."):
        return None
    return clean


def _joke_media_items(joke) -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    if joke is None:
        return items
    img = _safe_name(getattr(joke, "image_filename", None))
    vid = _safe_name(getattr(joke, "video_filename", None))
    thm = _safe_name(getattr(joke, "video_thumb", None))
    if img:
        items.append(("uploads", img))
    if vid:
        items.append(("clips", vid))
    if thm:
        items.append(("clip_thumbs", thm))
    return items


def _filename_referenced_elsewhere(kind: str, filename: str, exclude_joke_id: int | None) -> bool:
    """Return True if another Joke, JokeDraft, or ArchivedJoke still references this file."""
    from .models import ArchivedJoke, Joke, JokeDraft

    if kind == "uploads":
        q_joke = Joke.query.filter(Joke.image_filename == filename)
        if exclude_joke_id is not None:
            q_joke = q_joke.filter(Joke.id != exclude_joke_id)
        if q_joke.first():
            return True
        if JokeDraft.query.filter(JokeDraft.image_filename == filename).first():
            return True
        if ArchivedJoke.query.filter(ArchivedJoke.image_filename == filename).first():
            return True
    elif kind == "clips":
        q_joke = Joke.query.filter(Joke.video_filename == filename)
        if exclude_joke_id is not None:
            q_joke = q_joke.filter(Joke.id != exclude_joke_id)
        if q_joke.first():
            return True
        if JokeDraft.query.filter(JokeDraft.video_filename == filename).first():
            return True
        if ArchivedJoke.query.filter(ArchivedJoke.video_filename == filename).first():
            return True
    elif kind == "clip_thumbs":
        q_joke = Joke.query.filter(Joke.video_thumb == filename)
        if exclude_joke_id is not None:
            q_joke = q_joke.filter(Joke.id != exclude_joke_id)
        if q_joke.first():
            return True
        if JokeDraft.query.filter(JokeDraft.video_thumb == filename).first():
            return True
        if ArchivedJoke.query.filter(ArchivedJoke.video_thumb == filename).first():
            return True
    return False


def _move_file(src: str, dst: str) -> bool:
    if not os.path.isfile(src):
        return False
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.move(src, dst)
    return True


def _unlink_if_exists(path: str) -> bool:
    try:
        if os.path.isfile(path):
            os.unlink(path)
            return True
    except OSError:
        current_app.logger.exception("Failed to delete media file %s", path)
    return False


def quarantine_joke_media(joke) -> list[str]:
    """Move a joke's media files from public folders into the quarantine folder."""
    moved: list[str] = []
    joke_id = getattr(joke, "id", None)
    for kind, fname in _joke_media_items(joke):
        if _filename_referenced_elsewhere(kind, fname, exclude_joke_id=joke_id):
            continue
        src = os.path.join(_live_folder_for(kind), fname)
        dst = os.path.join(quarantine_folder_for(kind), fname)
        try:
            if _move_file(src, dst):
                moved.append(f"{kind}/{fname}")
        except OSError:
            current_app.logger.exception("Failed moving %s to quarantine", src)
    return moved


def restore_joke_media(joke) -> list[str]:
    """Move a joke's media files back from the quarantine folder to public folders."""
    restored: list[str] = []
    for kind, fname in _joke_media_items(joke):
        src = os.path.join(quarantine_folder_for(kind), fname)
        dst = os.path.join(_live_folder_for(kind), fname)
        try:
            if _move_file(src, dst):
                restored.append(f"{kind}/{fname}")
        except OSError:
            current_app.logger.exception("Failed restoring %s from quarantine", src)
    return restored


def delete_joke_media(joke, *, exclude_joke_id: int | None = None) -> list[str]:
    """Permanently delete a joke's media from both live and quarantine directories."""
    deleted: list[str] = []
    jid = exclude_joke_id if exclude_joke_id is not None else getattr(joke, "id", None)
    for kind, fname in _joke_media_items(joke):
        if _filename_referenced_elsewhere(kind, fname, exclude_joke_id=jid):
            continue
        live_path = os.path.join(_live_folder_for(kind), fname)
        quar_path = os.path.join(quarantine_folder_for(kind), fname)
        if _unlink_if_exists(live_path):
            deleted.append(f"{kind}/{fname}")
        if _unlink_if_exists(quar_path):
            deleted.append(f"quarantine/{kind}/{fname}")
    return deleted


def delete_many_jokes_media(jokes: Iterable) -> list[str]:
    """Delete media for a batch of jokes (e.g. when deleting a user)."""
    deleted: list[str] = []
    joke_list = list(jokes)
    for j in joke_list:
        deleted.extend(delete_joke_media(j))
    return deleted
