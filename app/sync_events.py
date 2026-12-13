"""Monotonic versioned sync log (Vxxxxxxxxx) for native mobile offline DB sync.

Every visible joke addition, edit, approval, quarantine, or deletion appends a
row to joke_sync_events in the same SQLite transaction via SQLAlchemy's
after_flush session hook. Pure vote/score changes do not increment the
catalog version; fresh scores are delivered alongside delta sync via
stats_since.
"""

from __future__ import annotations

from datetime import datetime
from sqlalchemy import event, func, inspect, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from .models import Joke, JokeSyncEvent


CONTENT_FIELDS = (
    "title",
    "body",
    "body_format",
    "salute_to",
    "category_id",
    "subcategory_id",
    "is_meme",
    "image_filename",
    "is_clip",
    "video_filename",
    "video_thumb",
    "video_duration",
    "video_size",
    "joke_auth_users_only",
)


def format_version(version: int) -> str:
    """Format an integer sync version as Vxxxxxxxxx (minimum 9 zero-padded digits)."""
    v = max(0, int(version or 0))
    return f"V{v:09d}"


def parse_version(raw) -> int | None:
    """Parse either an integer or a 'Vxxxxxxxxx' version string into an int."""
    if raw is None:
        return None
    if isinstance(raw, int):
        return raw if raw >= 0 else None
    s = str(raw).strip()
    if not s:
        return None
    if s[0] in ("V", "v"):
        s = s[1:]
    if not s.isdigit():
        return None
    return int(s)


def _is_visible_values(review_status, is_quarantined) -> bool:
    return (review_status or "approved") == "approved" and not bool(is_quarantined)


def _is_visible(joke: Joke) -> bool:
    return _is_visible_values(joke.review_status, joke.is_quarantined)


def _was_visible(joke: Joke) -> bool:
    state = inspect(joke)
    rs_hist = state.attrs.review_status.history
    q_hist = state.attrs.is_quarantined.history
    old_rs = rs_hist.deleted[0] if rs_hist.deleted else joke.review_status
    old_q = q_hist.deleted[0] if q_hist.deleted else joke.is_quarantined
    return _is_visible_values(old_rs, old_q)


def ensure_baseline(connection, *, exclude_count: int = 0) -> int:
    """Ensure joke_sync_events has at least a baseline version row.

    Returns the current maximum version.
    """
    current = connection.execute(select(func.max(JokeSyncEvent.version))).scalar()
    if current is not None:
        return int(current)

    visible_count = (
        connection.execute(
            select(func.count(Joke.id)).where(
                Joke.review_status == "approved",
                Joke.is_quarantined.is_(False),
            )
        ).scalar()
        or 0
    )
    baseline_version = max(1, int(visible_count) - max(0, int(exclude_count)))
    connection.execute(
        insert(JokeSyncEvent)
        .values(
            version=baseline_version,
            joke_id=None,
            action="baseline",
            created_at=datetime.utcnow(),
        )
        .on_conflict_do_nothing(index_elements=["version"])
    )
    current = connection.execute(select(func.max(JokeSyncEvent.version))).scalar()
    return int(current or baseline_version)


def get_sync_bounds(connection) -> tuple[int, int]:
    """Return (min_version, current_version), seeding the baseline if needed."""
    ensure_baseline(connection)
    row = connection.execute(
        select(func.min(JokeSyncEvent.version), func.max(JokeSyncEvent.version))
    ).one()
    min_v = int(row[0] or 1)
    max_v = int(row[1] or min_v)
    return min_v, max_v


def record_joke_sync_event(connection, joke_id: int, action: str) -> None:
    """Append a single sync event (upsert | delete) incrementing version by 1."""
    connection.execute(
        insert(JokeSyncEvent).values(
            joke_id=int(joke_id),
            action=action,
            created_at=datetime.utcnow(),
        )
    )


@event.listens_for(Session, "after_flush")
def track_joke_sync_events(session, flush_context):
    # Skip quickly if no Joke objects were touched in this flush.
    new_jokes = [obj for obj in session.new if isinstance(obj, Joke)]
    dirty_jokes = [obj for obj in session.dirty if isinstance(obj, Joke)]
    deleted_jokes = [obj for obj in session.deleted if isinstance(obj, Joke)]

    if not new_jokes and not dirty_jokes and not deleted_jokes:
        return

    events_to_write: list[tuple[int, str]] = []
    newly_visible_count = 0

    for obj in new_jokes:
        if obj.id is not None and _is_visible(obj):
            newly_visible_count += 1
            events_to_write.append((obj.id, "upsert"))

    for obj in dirty_jokes:
        if obj.id is None:
            continue
        now_vis = _is_visible(obj)
        prev_vis = _was_visible(obj)
        if now_vis and not prev_vis:
            events_to_write.append((obj.id, "upsert"))
        elif prev_vis and not now_vis:
            events_to_write.append((obj.id, "delete"))
        elif now_vis and prev_vis:
            state = inspect(obj)
            if any(state.attrs[f].history.has_changes() for f in CONTENT_FIELDS):
                events_to_write.append((obj.id, "upsert"))

    for obj in deleted_jokes:
        if obj.id is not None and _was_visible(obj):
            events_to_write.append((obj.id, "delete"))

    if not events_to_write:
        return

    connection = session.connection()
    # If this is the very first write on an unseeded table, seed baseline first
    # excluding the jokes just flushed in this transaction.
    ensure_baseline(connection, exclude_count=newly_visible_count)
    for joke_id, action in events_to_write:
        record_joke_sync_event(connection, joke_id, action)
