"""Short-TTL in-process cache for non-personalised aggregate database queries.

Caches only small, immutable/copied aggregate results (medals, rolling 24h
counts, leaderboards, and version-keyed catalog totals). Never caches rendered
HTML, CSRF tokens, or per-user responses.
"""
from collections import namedtuple
from datetime import datetime, timedelta
import threading
import time

from flask import current_app, has_app_context
from sqlalchemy import case, func

MAX_ENTRIES = 64

USER_MEDALS_TTL = 60.0
FEED_24H_COUNTS_TTL = 30.0
LEADERBOARD_TTL = 60.0
USER_COUNTS_TTL = 60.0
SYNC_TOTAL_TTL = 60.0

RepLeaderboardRow = namedtuple("RepLeaderboardRow", ("user_id", "username", "rep_delta"))
UpvoteLeaderboardRow = namedtuple("UpvoteLeaderboardRow", ("user_id", "username", "upvote_count"))
DownvoteLeaderboardRow = namedtuple(
    "DownvoteLeaderboardRow", ("user_id", "username", "downvote_count", "upvote_count")
)

_lock = threading.Lock()
_entries: dict[tuple, tuple[float, object]] = {}


def cache_enabled() -> bool:
    if not has_app_context():
        return False
    explicit = current_app.config.get("PUBLIC_CACHE_ENABLED")
    if explicit is False:
        return False
    if current_app.config.get("TESTING") and not current_app.config.get(
        "PUBLIC_CACHE_IN_TESTS", False
    ):
        return False
    return bool(explicit if explicit is not None else True)


def clear_public_cache() -> None:
    with _lock:
        _entries.clear()


def _scoped_key(key: tuple) -> tuple:
    db_uri = current_app.config.get("SQLALCHEMY_DATABASE_URI", "") if has_app_context() else ""
    return (db_uri, key)


def get_or_compute(key: tuple, ttl: float, loader, *, clock=time.monotonic):
    """Return a cached value for key if fresh; otherwise compute and store it."""
    if ttl <= 0 or not cache_enabled():
        return loader()

    full_key = _scoped_key(key)
    now = clock()
    with _lock:
        hit = _entries.get(full_key)
        if hit is not None and hit[0] > now:
            return hit[1]

    value = loader()
    expires_at = clock() + ttl
    with _lock:
        if len(_entries) >= MAX_ENTRIES and full_key not in _entries:
            cutoff = clock()
            expired = [k for k, (exp, _) in _entries.items() if exp <= cutoff]
            for k in expired:
                _entries.pop(k, None)
            if len(_entries) >= MAX_ENTRIES:
                oldest_key = min(_entries, key=lambda k: _entries[k][0])
                _entries.pop(oldest_key, None)
        _entries[full_key] = (expires_at, value)
    return value


def get_vote_leaderboards(lb_range: str):
    """Return cached (rep, upvote, downvote) leaderboard tuples for 24h/week/all."""
    normalized = lb_range if lb_range in ("24h", "week") else "all"

    def _load():
        from . import db
        from .models import Joke, User, Vote

        now = datetime.utcnow()
        cutoff = None
        if normalized == "24h":
            cutoff = now - timedelta(hours=24)
        elif normalized == "week":
            cutoff = now - timedelta(days=7)

        rep_query = (
            db.session.query(
                User.id,
                User.username,
                func.coalesce(func.sum(Vote.value), 0),
            )
            .join(Joke, Joke.user_id == User.id)
            .join(Vote, Vote.joke_id == Joke.id)
        )
        if cutoff:
            rep_query = rep_query.filter(Vote.created_at >= cutoff)
        rep_rows = tuple(
            RepLeaderboardRow(int(uid), username, int(rep_delta or 0))
            for uid, username, rep_delta in (
                rep_query.group_by(User.id, User.username)
                .having(func.coalesce(func.sum(Vote.value), 0) != 0)
                .order_by(func.sum(Vote.value).desc())
                .limit(50)
                .all()
            )
        )

        upvote_query = (
            db.session.query(
                User.id,
                User.username,
                func.count(Vote.id),
            )
            .join(Vote, Vote.user_id == User.id)
            .filter(Vote.value > 0)
        )
        if cutoff:
            upvote_query = upvote_query.filter(Vote.created_at >= cutoff)
        upvote_rows = tuple(
            UpvoteLeaderboardRow(int(uid), username, int(up_count or 0))
            for uid, username, up_count in (
                upvote_query.group_by(User.id, User.username)
                .order_by(func.count(Vote.id).desc())
                .limit(50)
                .all()
            )
        )

        downvote_sum = func.sum(case((Vote.value == -1, 1), else_=0))
        upvote_sum = func.sum(case((Vote.value > 0, 1), else_=0))
        downvote_query = db.session.query(
            User.id,
            User.username,
            downvote_sum,
            upvote_sum,
        ).join(Vote, Vote.user_id == User.id)
        if cutoff:
            downvote_query = downvote_query.filter(Vote.created_at >= cutoff)
        downvote_rows = tuple(
            DownvoteLeaderboardRow(
                int(uid), username, int(down_count or 0), int(up_count or 0)
            )
            for uid, username, down_count, up_count in (
                downvote_query.group_by(User.id, User.username)
                .having(downvote_sum > 0)
                .order_by(downvote_sum.desc())
                .limit(50)
                .all()
            )
        )

        return (rep_rows, upvote_rows, downvote_rows)

    return get_or_compute(("vote_leaderboards", normalized), LEADERBOARD_TTL, _load)
