"""Coalesced page-view counter to avoid a synchronous SQLite write on every homepage hit.

Buffers increments in memory per worker and flushes them atomically
(`count = count + delta`) either every FLUSH_BATCH views, every FLUSH_INTERVAL
seconds, or on clean worker exit. Never raises on transient DB lock errors.
"""
import atexit
import logging
import threading
import time

from flask import current_app, has_app_context
from sqlalchemy import text

log = logging.getLogger(__name__)

FLUSH_BATCH = 20
FLUSH_INTERVAL = 30.0

_lock = threading.Lock()
# keyed by (db_uri, page) -> {"base": int, "pending": int, "last_flush": float}
_state: dict[tuple[str, str], dict] = {}
_registered_apps: list = []


def buffer_enabled() -> bool:
    if not has_app_context():
        return False
    explicit = current_app.config.get("PAGEVIEW_BUFFER_ENABLED")
    if explicit is False:
        return False
    if current_app.config.get("TESTING") and not current_app.config.get(
        "PAGEVIEW_BUFFER_IN_TESTS", False
    ):
        return False
    return bool(explicit if explicit is not None else True)


def reset_page_view_buffer() -> None:
    with _lock:
        _state.clear()


def _db_atomic_add(page: str, delta: int) -> int:
    """Atomically add delta to page_views.count and return the authoritative total."""
    from . import db

    with db.engine.begin() as conn:
        if delta > 0:
            res = conn.execute(
                text("UPDATE page_views SET count = count + :delta WHERE page = :page"),
                {"delta": int(delta), "page": page},
            )
            if res.rowcount == 0:
                conn.execute(
                    text("INSERT INTO page_views (page, count) VALUES (:page, :delta)"),
                    {"page": page, "delta": int(delta)},
                )
        row = conn.execute(
            text("SELECT count FROM page_views WHERE page = :page LIMIT 1"),
            {"page": page},
        ).fetchone()
        if row is None:
            conn.execute(
                text("INSERT INTO page_views (page, count) VALUES (:page, 0)"),
                {"page": page},
            )
            return 0
        return int(row[0] or 0)


def record_page_view(
    page: str = "index",
    *,
    batch_size: int = FLUSH_BATCH,
    flush_interval: float = FLUSH_INTERVAL,
    clock=time.monotonic,
) -> int:
    """Record a view for `page` and return the current display count."""
    if not buffer_enabled():
        return _db_atomic_add(page, 1)

    db_uri = current_app.config.get("SQLALCHEMY_DATABASE_URI", "")
    key = (db_uri, page)
    now = clock()

    with _lock:
        entry = _state.get(key)
        if entry is None:
            entry = {"base": None, "pending": 0, "last_flush": now, "flushing": False}
            _state[key] = entry
        entry["pending"] += 1
        should_flush = not entry["flushing"] and (
            entry["base"] is None
            or entry["pending"] >= batch_size
            or (now - entry["last_flush"]) >= flush_interval
        )
        if not should_flush:
            return (entry["base"] or 0) + entry["pending"]
        delta_to_flush = entry["pending"]
        entry["pending"] = 0
        entry["last_flush"] = now
        entry["flushing"] = True

    try:
        total = _db_atomic_add(page, delta_to_flush)
    except Exception:
        log.warning("page_views flush skipped for %s (delta=%s)", page, delta_to_flush, exc_info=True)
        with _lock:
            entry = _state.get(key)
            if entry is None:
                entry = {"base": None, "pending": delta_to_flush, "last_flush": now, "flushing": False}
                _state[key] = entry
            else:
                entry["pending"] += delta_to_flush
                entry["flushing"] = False
            return (entry["base"] or 0) + entry["pending"]

    with _lock:
        entry = _state.get(key)
        if entry is None:
            _state[key] = {"base": total, "pending": 0, "last_flush": now, "flushing": False}
            return total
        entry["base"] = total
        entry["flushing"] = False
        return total + entry["pending"]


def flush_page_views(page: str | None = None, *, clock=time.monotonic) -> int:
    """Force-flush buffered page views for the current app's DB. Returns flushed count."""
    if not has_app_context():
        return 0
    db_uri = current_app.config.get("SQLALCHEMY_DATABASE_URI", "")
    to_flush: list[tuple[tuple[str, str], str, int]] = []
    now = clock()
    with _lock:
        for key, entry in list(_state.items()):
            k_uri, k_page = key
            if k_uri != db_uri:
                continue
            if page is not None and k_page != page:
                continue
            if entry["pending"] > 0:
                delta = entry["pending"]
                entry["pending"] = 0
                entry["last_flush"] = now
                to_flush.append((key, k_page, delta))

    flushed = 0
    for key, k_page, delta in to_flush:
        try:
            total = _db_atomic_add(k_page, delta)
            flushed += delta
            with _lock:
                if key in _state:
                    _state[key]["base"] = total
        except Exception:
            log.warning("page_views shutdown flush failed for %s", k_page, exc_info=True)
            with _lock:
                if key in _state:
                    _state[key]["pending"] += delta
    return flushed


def register_page_view_shutdown(app) -> None:
    if app not in _registered_apps:
        _registered_apps.append(app)


def _flush_on_exit() -> None:
    for app in list(_registered_apps):
        try:
            with app.app_context():
                flush_page_views()
        except Exception:
            pass


atexit.register(_flush_on_exit)
