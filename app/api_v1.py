"""Native mobile REST API (v1) with Bearer token auth and Vxxxxxxxxx delta sync."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import secrets
from datetime import datetime, timedelta
from functools import wraps

from flask import Blueprint, Response, current_app, g, jsonify, request
from flask_login import current_user
from sqlalchemy import case, func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.exc import StaleDataError

from . import db
from .banning import is_blacklisted
from .joke_formatting import prepare_joke_body
from .models import (
    ApiToken,
    Category,
    Comment,
    ForumReaction,
    ForumReply,
    ForumThread,
    Joke,
    JokeCommentReaction,
    JokeDupePair,
    JokeFollow,
    JokeReport,
    JokeSyncEvent,
    Message,
    MessageBlock,
    SiteSettings,
    Subcategory,
    User,
    Vote,
)
from .security import get_client_ip, ip_is_blocked, too_many_failed_logins
from .sync_events import format_version, get_sync_bounds, parse_version

api_v1_bp = Blueprint("api_v1", __name__, url_prefix="/api/v1")

TOKEN_PREFIX = "bfh_"
TOKEN_TTL_DAYS = 180
REACTION_TYPES = ("like", "love", "care", "haha", "wow", "sad", "angry")
REPORT_REASONS = (
    "Spam",
    "Harassment / Personal Attack",
    "Illegal Content",
    "Duplicate",
    "Wrong Category",
    "Other",
)


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.replace(microsecond=0).isoformat() + "Z"


def _parse_iso(raw: str | None) -> datetime | None:
    if not raw:
        return None
    s = str(raw).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1]
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def _hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _gzip_json(payload: dict, status: int = 200) -> Response:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ae = (request.headers.get("Accept-Encoding") or "").lower()
    if "gzip" in ae and len(raw) > 1024:
        body = gzip.compress(raw, compresslevel=6)
        resp = Response(body, status=status, mimetype="application/json")
        resp.headers["Content-Encoding"] = "gzip"
        resp.headers["Vary"] = "Accept-Encoding"
        resp.headers["Content-Length"] = str(len(body))
        return resp
    resp = Response(raw, status=status, mimetype="application/json")
    resp.headers["Content-Length"] = str(len(raw))
    return resp


def _media_config() -> dict:
    return {
        "asset_base": current_app.config.get("ASSET_BASE", ""),
        "uploads_url": current_app.config.get("UPLOADS_URL", ""),
        "clips_url": current_app.config.get("CLIPS_URL", ""),
        "thumbs_url": current_app.config.get("THUMBS_URL", ""),
        "upload_base": current_app.config.get("UPLOAD_BASE", ""),
    }


def _media_url(base_key: str, filename: str | None) -> str | None:
    if not filename:
        return None
    base = (current_app.config.get(base_key) or "").rstrip("/")
    fn = filename.lstrip("/")
    if not base:
        return "/" + fn
    return f"{base}/{fn}"


def _extract_bearer_token() -> str | None:
    auth = request.headers.get("Authorization") or ""
    if auth.lower().startswith("bearer "):
        tok = auth[7:].strip()
        if tok:
            return tok
    return None


def get_api_user() -> User | None:
    if hasattr(request, "_api_user_loaded"):
        return request._api_user

    request._api_user_loaded = True
    request._api_user = None
    request._api_token_obj = None

    raw = _extract_bearer_token()
    if raw:
        th = _hash_token(raw)
        now = datetime.utcnow()
        tok = ApiToken.query.filter(
            ApiToken.token_hash == th,
            ApiToken.revoked_at.is_(None),
            ApiToken.expires_at > now,
        ).first()
        if tok and tok.user:
            user = tok.user
            if not (
                is_blacklisted("username", user.username)
                or is_blacklisted("email", user.email)
            ):
                request._api_user = user
                request._api_token_obj = tok
                minute = now.replace(second=0, microsecond=0)
                touched = False
                if not tok.last_used_at or tok.last_used_at < minute:
                    tok.last_used_at = now
                    touched = True
                if not user.last_activity_at or user.last_activity_at < minute:
                    user.last_activity_at = now
                    touched = True
                if touched:
                    try:
                        db.session.commit()
                    except Exception:
                        db.session.rollback()
        return request._api_user

    if current_user.is_authenticated:
        request._api_user = current_user
        return current_user

    return None


def api_auth_required(allow_banned: bool = False):
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            user = get_api_user()
            if user is None:
                return jsonify({"ok": False, "error": "Authentication required"}), 401
            if not allow_banned and user.is_banned() and request.method in ("POST", "PUT", "PATCH", "DELETE"):
                return jsonify({
                    "ok": False,
                    "error": f"Your account is banned until {_iso(user.ban_until)}.",
                    "ban_until": _iso(user.ban_until),
                    "ban_reason": user.ban_reason,
                }), 403
            return fn(*args, **kwargs)
        return wrapper
    return decorator


def _serialize_user_summary(user: User, *, include_private: bool = False) -> dict:
    prof = user.profile
    data = {
        "id": user.id,
        "username": user.username,
        "reputation": int(user.reputation or 0),
        "is_admin": bool(user.is_admin),
        "is_moderator": bool(user.is_moderator),
        "created_at": _iso(user.created_at),
        "avatar_url": _media_url("UPLOADS_URL", prof.profile_picture) if (prof and prof.profile_picture) else None,
        "about_me": prof.about_me if prof else None,
        "location": prof.location if (prof and prof.show_location) else None,
        "age": prof.age if (prof and prof.show_age) else None,
    }
    if include_private:
        data.update({
            "email": user.email,
            "needs_moderator": bool(user.needs_moderator),
            "is_banned": bool(user.is_banned()),
            "ban_until": _iso(user.ban_until) if user.is_banned() else None,
            "ban_reason": user.ban_reason if user.is_banned() else None,
            "active_warnings": user.active_warning_count(),
        })
    return data


def _serialize_joke_row(joke: Joke, author_username: str, comment_count: int) -> dict:
    from .routes import joke_allows_double_vote

    return {
        "id": joke.id,
        "title": joke.title,
        "body": joke.body or "",
        "body_format": joke.body_format,
        "salute_to": joke.salute_to,
        "created_at": _iso(joke.created_at),
        "score": int(joke.score or 0),
        "comment_count": int(comment_count or 0),
        "user_id": joke.user_id,
        "author_username": author_username or "unknown",
        "category_id": joke.category_id,
        "subcategory_id": joke.subcategory_id,
        "is_meme": bool(joke.is_meme),
        "image_filename": joke.image_filename,
        "image_url": _media_url("UPLOADS_URL", joke.image_filename) if joke.image_filename else None,
        "is_clip": bool(joke.is_clip),
        "video_filename": joke.video_filename,
        "video_url": _media_url("CLIPS_URL", joke.video_filename) if joke.video_filename else None,
        "video_thumb": joke.video_thumb,
        "video_thumb_url": _media_url("THUMBS_URL", joke.video_thumb) if joke.video_thumb else None,
        "video_duration": joke.video_duration,
        "video_size": joke.video_size,
        "allows_double_vote": bool(joke_allows_double_vote(joke)),
        "auth_users_only": bool(joke.joke_auth_users_only),
    }


def _query_serialized_jokes(
    joke_ids: list[int] | None = None,
    *,
    include_auth_only: bool = False,
) -> list[dict]:
    comment_counts_sq = (
        db.session.query(
            Comment.joke_id.label("joke_id"),
            func.count(Comment.id).label("cnt"),
        )
        .group_by(Comment.joke_id)
        .subquery()
    )
    q = (
        db.session.query(
            Joke,
            User.username,
            func.coalesce(comment_counts_sq.c.cnt, 0),
        )
        .outerjoin(User, User.id == Joke.user_id)
        .outerjoin(comment_counts_sq, comment_counts_sq.c.joke_id == Joke.id)
        .filter(
            Joke.review_status == "approved",
            Joke.is_quarantined.is_(False),
        )
    )
    if not include_auth_only:
        q = q.filter(Joke.joke_auth_users_only.is_(False))
    if joke_ids is not None:
        if not joke_ids:
            return []
        q = q.filter(Joke.id.in_(joke_ids))
    q = q.order_by(Joke.id.asc())
    return [_serialize_joke_row(j, uname, cnt) for j, uname, cnt in q.all()]


def _taxonomy_payload() -> tuple[list[dict], list[dict]]:
    cats = [
        {"id": c.id, "slug": c.slug, "name": c.name}
        for c in Category.query.order_by(Category.name.asc()).all()
    ]
    subs = [
        {
            "id": s.id,
            "category_id": s.category_id,
            "slug": s.slug,
            "name": s.name,
            "sort_order": int(s.sort_order or 0),
        }
        for s in Subcategory.query.order_by(
            Subcategory.category_id.asc(), Subcategory.sort_order.asc(), Subcategory.name.asc()
        ).all()
    ]
    return cats, subs


def _blocked_user_ids(user: User | None) -> list[int]:
    if not user:
        return []
    rows = (
        db.session.query(MessageBlock.blocked_id)
        .filter(MessageBlock.blocker_id == user.id)
        .all()
    )
    return [int(r[0]) for r in rows]


# =====================================================================
# 1. AUTHENTICATION
# =====================================================================


@api_v1_bp.route("/auth/login", methods=["POST"])
def auth_login():
    from .auth import _audit_login_attempt

    data = request.get_json(silent=True) or {}
    username_or_email = (data.get("username") or "").strip()
    password = data.get("password") or ""
    device_name = (data.get("device_name") or "iPhone").strip()[:120]
    platform = (data.get("platform") or "ios").strip().lower()[:32] or "ios"

    ip = get_client_ip()
    if ip_is_blocked(ip):
        _audit_login_attempt(username_or_email=username_or_email, user_id=None, success=False)
        return jsonify({"ok": False, "error": "Login unavailable."}), 403
    if too_many_failed_logins(ip):
        _audit_login_attempt(username_or_email=username_or_email, user_id=None, success=False)
        return jsonify({"ok": False, "error": "Too many failed login attempts. Try again in a few minutes."}), 429

    if not username_or_email or not password:
        return jsonify({"ok": False, "error": "Username and password are required."}), 400

    if (
        is_blacklisted("username", username_or_email)
        or is_blacklisted("email", username_or_email.lower())
    ):
        _audit_login_attempt(username_or_email=username_or_email, user_id=None, success=False)
        return jsonify({"ok": False, "error": "Invalid credentials."}), 401

    user = User.query.filter(
        (User.username == username_or_email)
        | (User.email == username_or_email.lower())
    ).first()

    if user and (
        is_blacklisted("username", user.username)
        or is_blacklisted("email", user.email)
    ):
        _audit_login_attempt(username_or_email=username_or_email, user_id=user.id, success=False)
        return jsonify({"ok": False, "error": "Invalid credentials."}), 401

    if not user or not user.check_password(password):
        _audit_login_attempt(
            username_or_email=username_or_email,
            user_id=(user.id if user else None),
            success=False,
        )
        return jsonify({"ok": False, "error": "Invalid credentials."}), 401

    _audit_login_attempt(username_or_email=username_or_email, user_id=user.id, success=True)

    raw_token = TOKEN_PREFIX + secrets.token_urlsafe(36)
    now = datetime.utcnow()
    expires_at = now + timedelta(days=TOKEN_TTL_DAYS)
    tok = ApiToken(
        user_id=user.id,
        token_hash=_hash_token(raw_token),
        device_name=device_name,
        platform=platform,
        created_at=now,
        last_used_at=now,
        expires_at=expires_at,
    )
    user.last_activity_at = now
    db.session.add(tok)
    db.session.commit()

    return jsonify({
        "ok": True,
        "token": raw_token,
        "expires_at": _iso(expires_at),
        "user": _serialize_user_summary(user, include_private=True),
    })


@api_v1_bp.route("/auth/logout", methods=["POST"])
@api_auth_required(allow_banned=True)
def auth_logout():
    tok = getattr(request, "_api_token_obj", None)
    if tok is not None:
        tok.revoked_at = datetime.utcnow()
        db.session.commit()
    return jsonify({"ok": True})


@api_v1_bp.route("/auth/me", methods=["GET"])
@api_auth_required(allow_banned=True)
def auth_me():
    user = get_api_user()
    unread_messages = Message.query.filter(
        Message.recipient_id == user.id,
        Message.deleted_by_recipient.is_(False),
        Message.read_at.is_(None),
    ).count()

    has_unseen_comments = False
    has_unseen_followed = False
    try:
        from .comment_reads import user_has_unseen_comments
        has_unseen_comments = bool(user_has_unseen_comments(user.id))
    except Exception:
        pass
    try:
        from .follows import user_has_unseen_followed_comments
        has_unseen_followed = bool(user_has_unseen_followed_comments(user.id))
    except Exception:
        pass

    min_v, cur_v = get_sync_bounds(db.session.connection())
    db.session.commit()

    return jsonify({
        "ok": True,
        "user": _serialize_user_summary(user, include_private=True),
        "unread_messages": int(unread_messages),
        "has_unseen_comments": has_unseen_comments,
        "has_unseen_followed": has_unseen_followed,
        "blocked_user_ids": _blocked_user_ids(user),
        "sync": {
            "version": cur_v,
            "version_tag": format_version(cur_v),
            "min_event_version": min_v,
        },
    })


# =====================================================================
# 2. VERSIONED JOKES DB SYNC (Vxxxxxxxxx)
# =====================================================================


@api_v1_bp.route("/sync/version", methods=["GET"])
def sync_version():
    min_v, cur_v = get_sync_bounds(db.session.connection())
    db.session.commit()
    user = get_api_user()
    q_total = db.session.query(func.count(Joke.id)).filter(
        Joke.review_status == "approved", Joke.is_quarantined.is_(False)
    )
    if not user:
        q_total = q_total.filter(Joke.joke_auth_users_only.is_(False))
    total_jokes = q_total.scalar() or 0
    return jsonify({
        "ok": True,
        "version": cur_v,
        "version_tag": format_version(cur_v),
        "min_event_version": min_v,
        "total_jokes": int(total_jokes),
        "server_time": _iso(datetime.utcnow()),
    })


@api_v1_bp.route("/sync/bootstrap", methods=["GET"])
def sync_bootstrap():
    min_v, cur_v = get_sync_bounds(db.session.connection())
    db.session.commit()
    now = datetime.utcnow()

    user = get_api_user()
    cats, subs = _taxonomy_payload()
    jokes = _query_serialized_jokes(include_auth_only=bool(user))
    my_votes = {}
    blocked_ids = []
    if user:
        vote_rows = (
            db.session.query(Vote.joke_id, Vote.value)
            .filter(Vote.user_id == user.id)
            .all()
        )
        my_votes = {str(jid): int(val) for jid, val in vote_rows}
        blocked_ids = _blocked_user_ids(user)

    return _gzip_json({
        "ok": True,
        "version": cur_v,
        "version_tag": format_version(cur_v),
        "min_event_version": min_v,
        "server_time": _iso(now),
        "media": _media_config(),
        "categories": cats,
        "subcategories": subs,
        "jokes": jokes,
        "total_jokes": len(jokes),
        "my_votes": my_votes,
        "blocked_user_ids": blocked_ids,
    })


@api_v1_bp.route("/sync/changes", methods=["GET"])
def sync_changes():
    min_v, cur_v = get_sync_bounds(db.session.connection())
    db.session.commit()
    now = datetime.utcnow()

    since_raw = request.args.get("since")
    since = parse_version(since_raw)
    if since is None or since < min_v:
        return jsonify({
            "ok": True,
            "requires_bootstrap": True,
            "version": cur_v,
            "version_tag": format_version(cur_v),
            "min_event_version": min_v,
            "server_time": _iso(now),
        })

    # Clamp future version defensively
    if since > cur_v:
        since = cur_v

    delta_count = cur_v - since
    events = (
        JokeSyncEvent.query.filter(JokeSyncEvent.version > since)
        .order_by(JokeSyncEvent.version.asc())
        .all()
    )

    latest_action: dict[int, str] = {}
    for ev in events:
        if ev.joke_id is not None and ev.action in ("upsert", "delete"):
            latest_action[int(ev.joke_id)] = ev.action

    user = get_api_user()
    upsert_ids = [jid for jid, act in latest_action.items() if act == "upsert"]
    deleted_ids = sorted(jid for jid, act in latest_action.items() if act == "delete")

    upserted = (
        _query_serialized_jokes(upsert_ids, include_auth_only=bool(user))
        if upsert_ids
        else []
    )
    returned_ids = {j["id"] for j in upserted}
    # If an upserted joke was later hidden/removed, treat it as deleted
    for jid in upsert_ids:
        if jid not in returned_ids:
            deleted_ids.append(jid)
    deleted_ids = sorted(set(deleted_ids))

    # Optional fresh score & comment-count updates without inflating Vxxxxxxxxx
    score_updates = []
    stats_since = _parse_iso(request.args.get("stats_since"))
    if stats_since is not None:
        voted_ids = {
            r[0]
            for r in db.session.query(Vote.joke_id)
            .filter(Vote.created_at >= stats_since)
            .distinct()
            .limit(500)
            .all()
        }
        commented_ids = {
            r[0]
            for r in db.session.query(Comment.joke_id)
            .filter(Comment.created_at >= stats_since)
            .distinct()
            .limit(500)
            .all()
        }
        touched_ids = (voted_ids | commented_ids) - returned_ids - set(deleted_ids)
        if touched_ids:
            cc_sq = (
                db.session.query(
                    Comment.joke_id.label("joke_id"),
                    func.count(Comment.id).label("cnt"),
                )
                .filter(Comment.joke_id.in_(touched_ids))
                .group_by(Comment.joke_id)
                .subquery()
            )
            rows_q = (
                db.session.query(
                    Joke.id,
                    Joke.score,
                    func.coalesce(cc_sq.c.cnt, 0),
                )
                .outerjoin(cc_sq, cc_sq.c.joke_id == Joke.id)
                .filter(
                    Joke.id.in_(touched_ids),
                    Joke.review_status == "approved",
                    Joke.is_quarantined.is_(False),
                )
            )
            if not user:
                rows_q = rows_q.filter(Joke.joke_auth_users_only.is_(False))
            rows = rows_q.all()
            score_updates = [
                {"id": int(jid), "score": int(sc or 0), "comment_count": int(cnt or 0)}
                for jid, sc, cnt in rows
            ]

    include_taxonomy = (request.args.get("include_taxonomy") or "").strip().lower() in ("1", "true", "yes")
    cats, subs = _taxonomy_payload() if (include_taxonomy or delta_count > 0) else (None, None)

    my_votes = None
    blocked_ids = None
    if user:
        relevant_ids = set(returned_ids) | {u["id"] for u in score_updates}
        if relevant_ids:
            vrows = (
                db.session.query(Vote.joke_id, Vote.value)
                .filter(Vote.user_id == user.id, Vote.joke_id.in_(relevant_ids))
                .all()
            )
            my_votes = {str(jid): int(val) for jid, val in vrows}
        else:
            my_votes = {}
        blocked_ids = _blocked_user_ids(user)

    payload = {
        "ok": True,
        "requires_bootstrap": False,
        "since": since,
        "since_tag": format_version(since),
        "version": cur_v,
        "version_tag": format_version(cur_v),
        "min_event_version": min_v,
        "delta_count": delta_count,
        "server_time": _iso(now),
        "upserted": upserted,
        "deleted_ids": deleted_ids,
        "score_updates": score_updates,
    }
    if cats is not None:
        payload["categories"] = cats
        payload["subcategories"] = subs
    if my_votes is not None:
        payload["my_votes"] = my_votes
        payload["blocked_user_ids"] = blocked_ids

    return _gzip_json(payload)


# =====================================================================
# 3. JOKES DETAIL, SUBMIT, VOTE, COMMENTS, REACTIONS, FOLLOW, REPORT
# =====================================================================


def _serialize_comment(c: Comment, reaction_counts: dict[str, int], user_reaction: str | None) -> dict:
    quoted = None
    if c.quoted_comment is not None:
        q = c.quoted_comment
        quoted = {
            "id": q.id,
            "author_username": q.author.username if q.author else "unknown",
            "body": (q.body or "")[:240],
        }
    return {
        "id": c.id,
        "joke_id": c.joke_id,
        "user_id": c.user_id,
        "author_username": c.author.username if c.author else "unknown",
        "body": c.body or "",
        "created_at": _iso(c.created_at),
        "quoted_comment": quoted,
        "reactions": reaction_counts,
        "user_reaction": user_reaction,
    }


@api_v1_bp.route("/jokes/<int:joke_id>", methods=["GET"])
def get_joke_detail(joke_id: int):
    joke = Joke.query.get(joke_id)
    user = get_api_user()
    if not joke:
        return jsonify({"ok": False, "error": "Joke not found"}), 404

    is_staff = bool(user and (user.is_admin or user.is_moderator))
    is_owner = bool(user and user.id == joke.user_id)
    if (joke.review_status != "approved" or joke.is_quarantined) and not (is_staff or is_owner):
        return jsonify({"ok": False, "error": "Joke not found"}), 404
    if joke.joke_auth_users_only and not user:
        return jsonify({"ok": False, "error": "Joke not found"}), 404

    comments = (
        Comment.query.filter_by(joke_id=joke.id)
        .order_by(Comment.created_at.asc(), Comment.id.asc())
        .all()
    )
    comment_ids = [c.id for c in comments]
    counts_by_cid: dict[int, dict[str, int]] = {}
    user_react_by_cid: dict[int, str] = {}
    if comment_ids:
        r_rows = (
            db.session.query(
                JokeCommentReaction.comment_id,
                JokeCommentReaction.reaction_type,
                func.count(JokeCommentReaction.id),
            )
            .filter(JokeCommentReaction.comment_id.in_(comment_ids))
            .group_by(JokeCommentReaction.comment_id, JokeCommentReaction.reaction_type)
            .all()
        )
        for cid, rtype, cnt in r_rows:
            counts_by_cid.setdefault(int(cid), {})[rtype] = int(cnt)
        if user:
            u_rows = (
                db.session.query(
                    JokeCommentReaction.comment_id,
                    JokeCommentReaction.reaction_type,
                )
                .filter(
                    JokeCommentReaction.user_id == user.id,
                    JokeCommentReaction.comment_id.in_(comment_ids),
                )
                .all()
            )
            for cid, rtype in u_rows:
                user_react_by_cid[int(cid)] = rtype

    user_vote = 0
    is_following = False
    if user:
        v = Vote.query.filter_by(user_id=user.id, joke_id=joke.id).first()
        if v:
            user_vote = int(v.value)
        is_following = (
            JokeFollow.query.filter_by(user_id=user.id, joke_id=joke.id).first() is not None
        )
        # Mark author / follower unseen comment notifications as seen
        try:
            if user.id == joke.user_id:
                from .comment_reads import mark_joke_comments_seen
                mark_joke_comments_seen(user.id, joke.id)
            if is_following:
                from .follows import mark_followed_joke_seen
                mark_followed_joke_seen(user.id, joke.id)
        except Exception:
            pass

    voters_count = Vote.query.filter_by(joke_id=joke.id).count()
    joke_data = _serialize_joke_row(
        joke,
        joke.author.username if joke.author else "unknown",
        len(comments),
    )

    return jsonify({
        "ok": True,
        "joke": joke_data,
        "user_vote": user_vote,
        "is_following": is_following,
        "voters_count": int(voters_count),
        "comments": [
            _serialize_comment(c, counts_by_cid.get(c.id, {}), user_react_by_cid.get(c.id))
            for c in comments
        ],
    })


@api_v1_bp.route("/jokes", methods=["POST"])
@api_auth_required()
def submit_joke_api():
    from .routes import (
        approved_jokes_query,
        normalize_salute_to,
        resolve_category_subcategory,
    )

    user = get_api_user()
    data = request.get_json(silent=True) or {}

    raw_body = (data.get("body") or "").strip()
    raw_format = data.get("body_format")
    if isinstance(raw_format, dict):
        raw_format = json.dumps(raw_format, ensure_ascii=False)

    body, body_format = prepare_joke_body(raw_body, raw_format, user)
    if not body:
        return jsonify({"ok": False, "error": "Joke text is required."}), 400

    category_id, subcategory_id = resolve_category_subcategory(
        data.get("category_id"), data.get("subcategory_id")
    )
    salute_to = normalize_salute_to(
        data.get("salute_to") or "", actor_username=user.username
    )
    confirm_original = bool(data.get("confirm_original"))

    # Duplicate checks (mirror web submit)
    try:
        from .similarity import hard_block_recent_duplicate

        hard = hard_block_recent_duplicate(body, actor_user_id=user.id)
    except Exception:
        current_app.logger.exception("api_v1 hard_block_recent_duplicate failed")
        hard = None

    if hard:
        joke_hit, score, method = hard
        return jsonify({
            "ok": False,
            "error": "A very similar joke was posted recently.",
            "duplicate_warning": True,
            "hard_block": True,
            "similar": [{
                "id": joke_hit.id,
                "body": (joke_hit.body or "")[:300],
                "author_username": joke_hit.author.username if joke_hit.author else "unknown",
                "score": round(float(score), 3),
                "method": method,
            }],
        }), 409

    if not confirm_original:
        try:
            from .similarity import find_recent_quick_dupes, find_similar_jokes

            fuzzy_pool = (
                approved_jokes_query()
                .filter_by(is_meme=False, is_clip=False)
                .order_by(Joke.id.desc())
                .limit(800)
                .all()
            )

            def _load_by_ids(ids):
                return approved_jokes_query().filter(Joke.id.in_(list(ids))).all()

            similar = find_similar_jokes(
                body,
                jokes_for_fuzzy=fuzzy_pool,
                joke_by_id={j.id: j for j in fuzzy_pool},
                load_jokes_by_ids=_load_by_ids,
                limit=6,
                fuzzy_min=0.72,
                embed_min=0.72,
            )
            for j, sc, meth in find_recent_quick_dupes(
                body,
                actor_user_id=user.id,
                hours=48,
                same_user_min=0.85,
                site_exact_only=False,
                site_min=0.92,
            ):
                if not any(s[0].id == j.id for s in similar):
                    similar.append((j, sc, meth))
            similar.sort(key=lambda t: t[1], reverse=True)
            similar = similar[:6]
            if similar:
                return jsonify({
                    "ok": False,
                    "error": "Similar jokes found. Confirm original to post anyway.",
                    "duplicate_warning": True,
                    "hard_block": False,
                    "similar": [
                        {
                            "id": j.id,
                            "body": (j.body or "")[:300],
                            "author_username": j.author.username if j.author else "unknown",
                            "score": round(float(sc), 3),
                            "method": meth,
                        }
                        for j, sc, meth in similar
                    ],
                }), 409
        except Exception:
            current_app.logger.exception("api_v1 similar-joke check failed; posting anyway")

    # Rate limits
    settings = SiteSettings.get()
    if settings.max_jokes_per_hour and settings.max_jokes_per_hour > 0:
        hour_count = Joke.query.filter(
            Joke.user_id == user.id,
            Joke.created_at >= func.datetime("now", "-1 hour"),
        ).count()
        if hour_count >= settings.max_jokes_per_hour:
            return jsonify({
                "ok": False,
                "error": f"Rate limit: {settings.max_jokes_per_hour}/hour. Try again later.",
            }), 429

    if settings.max_jokes_per_day and settings.max_jokes_per_day > 0:
        day_count = Joke.query.filter(
            Joke.user_id == user.id,
            Joke.created_at >= func.datetime("now", "-1 day"),
        ).count()
        if day_count >= settings.max_jokes_per_day:
            return jsonify({
                "ok": False,
                "error": f"Daily limit: {settings.max_jokes_per_day}/day. Try again later.",
            }), 429

    joke = Joke(
        body=body,
        body_format=body_format,
        category_id=category_id,
        subcategory_id=subcategory_id,
        is_clip=False,
        is_meme=False,
        salute_to=salute_to,
        title=body[:80],
        user_id=user.id,
        review_status="pending" if user.needs_moderator else "approved",
    )
    db.session.add(joke)
    db.session.flush()

    matched_id = data.get("matched_joke_id")
    matched_sc = data.get("matched_score")
    if matched_id:
        try:
            mid = int(matched_id)
            if mid != joke.id:
                older_id, newer_id = min(mid, joke.id), max(mid, joke.id)
                if not JokeDupePair.query.filter_by(
                    joke_older_id=older_id, joke_newer_id=newer_id
                ).first():
                    db.session.add(
                        JokeDupePair(
                            joke_older_id=older_id,
                            joke_newer_id=newer_id,
                            score=min(1.0, max(0.0, float(matched_sc or 0.85))),
                            method="embed",
                            status="pending",
                            detail="User confirmed original on iOS submit",
                        )
                    )
        except Exception:
            pass

    if joke.review_status == "approved":
        db.session.add(Vote(user_id=user.id, joke_id=joke.id, value=1))
        joke.score = (joke.score or 0) + 1
        user.reputation = (user.reputation or 0) + 1

    db.session.commit()

    if joke.review_status == "approved":
        try:
            from .embed_outbox import enqueue_joke_upsert
            enqueue_joke_upsert(joke_id=joke.id, body=joke.body, is_meme=False, is_clip=False)
        except Exception:
            pass

    _, cur_v = get_sync_bounds(db.session.connection())
    db.session.commit()

    return jsonify({
        "ok": True,
        "review_status": joke.review_status,
        "joke": _serialize_joke_row(joke, user.username, 0),
        "version": cur_v,
        "version_tag": format_version(cur_v),
    }), 201


@api_v1_bp.route("/jokes/<int:joke_id>", methods=["DELETE"])
@api_auth_required()
def delete_joke_api(joke_id: int):
    user = get_api_user()
    joke = Joke.query.get(joke_id)
    if not joke:
        return jsonify({"ok": False, "error": "Joke not found"}), 404
    if joke.user_id != user.id and not (user.is_admin or user.is_moderator):
        return jsonify({"ok": False, "error": "Not authorized to delete this joke"}), 403

    Vote.query.filter_by(joke_id=joke.id).delete()
    Comment.query.filter_by(joke_id=joke.id).delete()
    JokeFollow.query.filter_by(joke_id=joke.id).delete()
    db.session.delete(joke)
    db.session.commit()

    _, cur_v = get_sync_bounds(db.session.connection())
    db.session.commit()
    return jsonify({"ok": True, "deleted_id": joke_id, "version": cur_v, "version_tag": format_version(cur_v)})


@api_v1_bp.route("/jokes/<int:joke_id>/vote", methods=["POST"])
@api_auth_required()
def vote_joke_api(joke_id: int):
    from .routes import joke_allows_double_vote

    user = get_api_user()
    joke = Joke.query.get(joke_id)
    if not joke:
        return jsonify({"ok": False, "error": "Joke not found"}), 404

    data = request.get_json(silent=True) or {}
    direction = data.get("direction")
    if direction not in ("up", "down"):
        return jsonify({"ok": False, "error": "Invalid vote direction"}), 400

    if joke.user_id == user.id:
        return jsonify({"ok": False, "error": "You cannot vote on your own joke"}), 403
    if direction == "down" and user.is_banned():
        return jsonify({"ok": False, "error": "Banned users cannot downvote"}), 403
    if direction == "down" and user.needs_moderator:
        return jsonify({"ok": False, "error": "Accounts under review cannot downvote"}), 403

    if direction == "down":
        value = -1
    else:
        try:
            strength = int(data.get("strength", 1))
        except (TypeError, ValueError):
            strength = 1
        if strength not in (1, 2):
            strength = 1
        if strength == 2 and not joke_allows_double_vote(joke):
            strength = 1
        value = strength

    author = joke.author

    def apply_delta(delta: int) -> None:
        joke.score = (joke.score or 0) + delta
        if author is not None:
            author.reputation = (author.reputation or 0) + delta

    existing = Vote.query.filter_by(user_id=user.id, joke_id=joke.id).first()
    user_vote = 0
    try:
        if existing:
            old = existing.value
            if old == value:
                db.session.delete(existing)
                apply_delta(-old)
                user_vote = 0
            else:
                existing.value = value
                apply_delta(value - old)
                user_vote = value
        else:
            db.session.add(Vote(user_id=user.id, joke_id=joke.id, value=value))
            apply_delta(value)
            user_vote = value
        db.session.commit()
    except (IntegrityError, StaleDataError):
        db.session.rollback()
        joke = Joke.query.get(joke_id)
        existing = Vote.query.filter_by(user_id=user.id, joke_id=joke_id).first()
        user_vote = int(existing.value) if existing else 0

    return jsonify({
        "ok": True,
        "joke_id": joke.id,
        "score": int(joke.score or 0),
        "user_vote": user_vote,
    })


@api_v1_bp.route("/jokes/<int:joke_id>/voters", methods=["GET"])
def joke_voters_api(joke_id: int):
    joke = Joke.query.get(joke_id)
    if not joke:
        return jsonify({"ok": False, "error": "Joke not found"}), 404
    rows = (
        db.session.query(User.username, Vote.value)
        .join(Vote, Vote.user_id == User.id)
        .filter(Vote.joke_id == joke.id)
        .order_by(Vote.value.desc(), User.username.asc())
        .all()
    )
    return jsonify({
        "ok": True,
        "joke_id": joke.id,
        "voters": [{"username": u, "value": int(v)} for u, v in rows],
    })


@api_v1_bp.route("/jokes/<int:joke_id>/comments", methods=["POST"])
@api_auth_required()
def post_comment_api(joke_id: int):
    from .routes import maybe_sanitize_post_html

    user = get_api_user()
    joke = Joke.query.get(joke_id)
    if not joke or joke.review_status != "approved" or joke.is_quarantined:
        return jsonify({"ok": False, "error": "Joke not found"}), 404

    data = request.get_json(silent=True) or {}
    body = maybe_sanitize_post_html((data.get("body") or "").strip(), user)
    if not body:
        return jsonify({"ok": False, "error": "Comment cannot be empty"}), 400

    quoted_id = data.get("quoted_comment_id")
    quoted_comment = None
    if quoted_id:
        quoted_comment = Comment.query.filter_by(id=int(quoted_id), joke_id=joke.id).first()

    comment = Comment(
        body=body,
        user_id=user.id,
        joke_id=joke.id,
        quoted_comment_id=quoted_comment.id if quoted_comment else None,
    )
    db.session.add(comment)
    db.session.commit()

    if data.get("follow", True):
        try:
            from .follows import follow_joke
            follow_joke(user.id, joke.id)
        except Exception:
            pass

    return jsonify({
        "ok": True,
        "comment": _serialize_comment(comment, {}, None),
    }), 201


@api_v1_bp.route("/comments/<int:comment_id>/react", methods=["POST"])
@api_auth_required()
def react_comment_api(comment_id: int):
    user = get_api_user()
    comment = Comment.query.get(comment_id)
    if not comment:
        return jsonify({"ok": False, "error": "Comment not found"}), 404

    data = request.get_json(silent=True) or {}
    reaction_type = data.get("reaction_type")
    if (
        reaction_type is not None
        and reaction_type != "none"
        and reaction_type not in REACTION_TYPES
    ):
        return jsonify({"ok": False, "error": "Invalid reaction type"}), 400

    existing = JokeCommentReaction.query.filter_by(
        user_id=user.id, comment_id=comment.id
    ).first()
    if reaction_type in (None, "none") or (existing and existing.reaction_type == reaction_type):
        if existing:
            db.session.delete(existing)
            db.session.commit()
        user_reaction = None
    else:
        if not existing:
            existing = JokeCommentReaction(
                user_id=user.id, comment_id=comment.id, reaction_type=reaction_type
            )
            db.session.add(existing)
        else:
            existing.reaction_type = reaction_type
        db.session.commit()
        user_reaction = existing.reaction_type

    rows = (
        db.session.query(JokeCommentReaction.reaction_type, func.count(JokeCommentReaction.id))
        .filter_by(comment_id=comment.id)
        .group_by(JokeCommentReaction.reaction_type)
        .all()
    )
    return jsonify({
        "ok": True,
        "comment_id": comment.id,
        "user_reaction": user_reaction,
        "counts": {rt: int(cnt) for rt, cnt in rows},
    })


@api_v1_bp.route("/jokes/<int:joke_id>/follow", methods=["POST", "DELETE"])
@api_auth_required()
def follow_joke_api(joke_id: int):
    user = get_api_user()
    joke = Joke.query.get(joke_id)
    if not joke:
        return jsonify({"ok": False, "error": "Joke not found"}), 404

    if request.method == "POST":
        from .follows import follow_joke
        follow_joke(user.id, joke.id)
        return jsonify({"ok": True, "is_following": True})
    else:
        from .follows import unfollow_joke
        unfollow_joke(user.id, joke.id)
        return jsonify({"ok": True, "is_following": False})


@api_v1_bp.route("/jokes/<int:joke_id>/report", methods=["POST"])
@api_auth_required(allow_banned=True)
def report_joke_api(joke_id: int):
    user = get_api_user()
    joke = Joke.query.get(joke_id)
    if not joke:
        return jsonify({"ok": False, "error": "Joke not found"}), 404

    data = request.get_json(silent=True) or {}
    reason = (data.get("reason") or "Other").strip()[:80]
    details = (data.get("details") or "").strip()[:1000] or None
    rep = JokeReport(
        joke_id=joke.id,
        reporter_id=user.id,
        reason=reason,
        details=details,
    )
    db.session.add(rep)
    db.session.commit()
    return jsonify({"ok": True, "report_id": rep.id}), 201


# =====================================================================
# 4. MEDIA UPLOAD SIGNING (TUS)
# =====================================================================


@api_v1_bp.route("/uploads/sign", methods=["POST"])
@api_auth_required()
def uploads_sign_api():
    from .routes import _uploads_serializer

    user = get_api_user()
    data = request.get_json(silent=True) or {}
    joke_type = (data.get("joke_type") or "").strip().lower()
    if joke_type not in ("meme", "clip"):
        return jsonify({"ok": False, "error": "Invalid joke_type (must be meme or clip)"}), 400

    token = _uploads_serializer().dumps({"uid": user.id, "jt": joke_type})
    upload_base = (current_app.config.get("UPLOAD_BASE") or "").rstrip("/")
    return jsonify({
        "ok": True,
        "token": token,
        "upload_endpoint": f"{upload_base}/files/" if upload_base else "/files/",
        "max_clip_size_mb": int(os.environ.get("MAX_CLIP_SIZE", "150") or "150"),
        "max_clip_length_sec": int(os.environ.get("MAX_CLIP_LENGTH", "90") or "90"),
    })


# =====================================================================
# 5. DIRECT MESSAGES
# =====================================================================


def _serialize_message(m: Message) -> dict:
    return {
        "id": m.id,
        "subject": m.subject or "",
        "body": m.body or "",
        "created_at": _iso(m.created_at),
        "read_at": _iso(m.read_at),
        "sender_id": m.sender_id,
        "sender_username": m.sender.username if m.sender else "unknown",
        "recipient_id": m.recipient_id,
        "recipient_username": m.recipient.username if m.recipient else "unknown",
        "image_url": f"/static/msg/{m.attachment.filename}" if m.attachment else None,
    }


@api_v1_bp.route("/messages", methods=["GET", "POST"])
@api_auth_required(allow_banned=True)
def messages_api():
    user = get_api_user()
    if request.method == "GET":
        box = (request.args.get("box") or "inbox").strip().lower()
        if box == "sent":
            rows = (
                Message.query.filter(
                    Message.sender_id == user.id,
                    Message.deleted_by_sender.is_(False),
                )
                .order_by(Message.created_at.desc())
                .limit(100)
                .all()
            )
        else:
            rows = (
                Message.query.filter(
                    Message.recipient_id == user.id,
                    Message.deleted_by_recipient.is_(False),
                )
                .order_by(Message.created_at.desc())
                .limit(100)
                .all()
            )
        unread = Message.query.filter(
            Message.recipient_id == user.id,
            Message.deleted_by_recipient.is_(False),
            Message.read_at.is_(None),
        ).count()
        return jsonify({
            "ok": True,
            "box": box,
            "unread_count": int(unread),
            "messages": [_serialize_message(m) for m in rows],
        })

    # POST send message
    if user.is_banned():
        return jsonify({"ok": False, "error": "Banned users cannot send messages."}), 403

    data = request.get_json(silent=True) or {}
    recipient_name = (data.get("recipient_username") or "").strip()
    subject = (data.get("subject") or "").strip()[:200]
    body = (data.get("body") or "").strip()

    if not recipient_name or not body:
        return jsonify({"ok": False, "error": "Recipient and message body are required."}), 400

    recipient = User.query.filter(func.lower(User.username) == recipient_name.lower()).first()
    if not recipient:
        return jsonify({"ok": False, "error": "Recipient not found."}), 404
    if recipient.id == user.id:
        return jsonify({"ok": False, "error": "You cannot message yourself."}), 400

    blocked = MessageBlock.query.filter(
        or_(
            (MessageBlock.blocker_id == recipient.id) & (MessageBlock.blocked_id == user.id),
            (MessageBlock.blocker_id == user.id) & (MessageBlock.blocked_id == recipient.id),
        )
    ).first()
    if blocked:
        return jsonify({"ok": False, "error": "Messaging is blocked between these accounts."}), 403

    msg = Message(
        sender_id=user.id,
        recipient_id=recipient.id,
        subject=subject or None,
        body=body,
    )
    db.session.add(msg)
    db.session.commit()
    return jsonify({"ok": True, "message": _serialize_message(msg)}), 201


@api_v1_bp.route("/messages/<int:message_id>", methods=["GET", "DELETE"])
@api_auth_required(allow_banned=True)
def message_detail_api(message_id: int):
    user = get_api_user()
    msg = Message.query.get(message_id)
    if not msg or (msg.sender_id != user.id and msg.recipient_id != user.id):
        return jsonify({"ok": False, "error": "Message not found"}), 404

    if request.method == "DELETE":
        if msg.sender_id == user.id:
            msg.deleted_by_sender = True
        if msg.recipient_id == user.id:
            msg.deleted_by_recipient = True
        db.session.commit()
        return jsonify({"ok": True})

    if msg.recipient_id == user.id and msg.read_at is None:
        msg.read_at = datetime.utcnow()
        db.session.commit()

    other_id = msg.sender_id if msg.recipient_id == user.id else msg.recipient_id
    thread = (
        Message.query.filter(
            or_(
                (Message.sender_id == user.id) & (Message.recipient_id == other_id) & Message.deleted_by_sender.is_(False),
                (Message.sender_id == other_id) & (Message.recipient_id == user.id) & Message.deleted_by_recipient.is_(False),
            )
        )
        .order_by(Message.created_at.asc())
        .limit(100)
        .all()
    )
    # Mark any unread messages from other user as read
    changed = False
    now = datetime.utcnow()
    for m in thread:
        if m.recipient_id == user.id and m.read_at is None:
            m.read_at = now
            changed = True
    if changed:
        db.session.commit()

    return jsonify({
        "ok": True,
        "message": _serialize_message(msg),
        "thread": [_serialize_message(m) for m in thread],
    })


# =====================================================================
# 6. USERS, BLOCKING, LEADERBOARD, FORUM, SITE INFO
# =====================================================================


@api_v1_bp.route("/users/search", methods=["GET"])
def search_users_api():
    q = (request.args.get("q") or "").strip()
    if len(q) < 1:
        return jsonify({"ok": True, "users": []})
    rows = (
        User.query.filter(User.username.ilike(f"%{q}%"))
        .order_by(User.reputation.desc())
        .limit(15)
        .all()
    )
    return jsonify({
        "ok": True,
        "users": [{"id": u.id, "username": u.username, "reputation": int(u.reputation or 0)} for u in rows],
    })


@api_v1_bp.route("/users/<username>", methods=["GET"])
def user_profile_api(username: str):
    target = User.query.filter(func.lower(User.username) == username.strip().lower()).first()
    if not target:
        return jsonify({"ok": False, "error": "User not found"}), 404

    joke_count = Joke.query.filter_by(
        user_id=target.id, review_status="approved", is_quarantined=False
    ).count()
    comment_count = Comment.query.filter_by(user_id=target.id).count()
    recent_ids = [
        r[0]
        for r in db.session.query(Joke.id)
        .filter_by(user_id=target.id, review_status="approved", is_quarantined=False)
        .order_by(Joke.created_at.desc())
        .limit(20)
        .all()
    ]
    recent_jokes = _query_serialized_jokes(recent_ids) if recent_ids else []
    recent_jokes.sort(key=lambda j: j["id"], reverse=True)

    me = get_api_user()
    is_blocked = False
    if me and me.id != target.id:
        is_blocked = (
            MessageBlock.query.filter_by(blocker_id=me.id, blocked_id=target.id).first() is not None
        )

    return jsonify({
        "ok": True,
        "user": _serialize_user_summary(target, include_private=bool(me and me.id == target.id)),
        "stats": {
            "jokes": int(joke_count),
            "comments": int(comment_count),
            "reputation": int(target.reputation or 0),
        },
        "is_blocked": is_blocked,
        "recent_jokes": recent_jokes,
    })


@api_v1_bp.route("/users/<int:user_id>/block", methods=["POST", "DELETE"])
@api_auth_required(allow_banned=True)
def block_user_api(user_id: int):
    me = get_api_user()
    if user_id == me.id:
        return jsonify({"ok": False, "error": "Cannot block yourself"}), 400
    target = User.query.get(user_id)
    if not target:
        return jsonify({"ok": False, "error": "User not found"}), 404

    existing = MessageBlock.query.filter_by(blocker_id=me.id, blocked_id=target.id).first()
    if request.method == "POST":
        if not existing:
            db.session.add(MessageBlock(blocker_id=me.id, blocked_id=target.id))
            db.session.commit()
        return jsonify({"ok": True, "blocked": True, "user_id": user_id})
    else:
        if existing:
            db.session.delete(existing)
            db.session.commit()
        return jsonify({"ok": True, "blocked": False, "user_id": user_id})


@api_v1_bp.route("/leaderboard", methods=["GET"])
def leaderboard_api():
    lb_range = (request.args.get("range") or "week").strip().lower()
    if lb_range not in ("24h", "week", "all"):
        lb_range = "week"

    now = datetime.utcnow()
    cutoff = None
    if lb_range == "24h":
        cutoff = now - timedelta(hours=24)
    elif lb_range == "week":
        cutoff = now - timedelta(days=7)

    rep_q = (
        db.session.query(
            User.id,
            User.username,
            func.coalesce(func.sum(Vote.value), 0).label("rep_delta"),
        )
        .join(Joke, Joke.user_id == User.id)
        .join(Vote, Vote.joke_id == Joke.id)
    )
    if cutoff:
        rep_q = rep_q.filter(Vote.created_at >= cutoff)
    rep_rows = (
        rep_q.group_by(User.id, User.username)
        .having(func.coalesce(func.sum(Vote.value), 0) != 0)
        .order_by(func.sum(Vote.value).desc())
        .limit(50)
        .all()
    )

    up_q = (
        db.session.query(User.id, User.username, func.count(Vote.id))
        .join(Vote, Vote.user_id == User.id)
        .filter(Vote.value > 0)
    )
    if cutoff:
        up_q = up_q.filter(Vote.created_at >= cutoff)
    up_rows = up_q.group_by(User.id, User.username).order_by(func.count(Vote.id).desc()).limit(50).all()

    down_sum = func.sum(case((Vote.value == -1, 1), else_=0))
    up_sum = func.sum(case((Vote.value > 0, 1), else_=0))
    dn_q = db.session.query(User.id, User.username, down_sum, up_sum).join(Vote, Vote.user_id == User.id)
    if cutoff:
        dn_q = dn_q.filter(Vote.created_at >= cutoff)
    dn_rows = (
        dn_q.group_by(User.id, User.username)
        .having(down_sum > 0)
        .order_by(down_sum.desc())
        .limit(50)
        .all()
    )

    return jsonify({
        "ok": True,
        "range": lb_range,
        "reputation": [{"user_id": uid, "username": u, "score": int(s)} for uid, u, s in rep_rows],
        "upvoters": [{"user_id": uid, "username": u, "count": int(c)} for uid, u, c in up_rows],
        "downvoters": [
            {"user_id": uid, "username": u, "downvotes": int(d or 0), "upvotes": int(up or 0)}
            for uid, u, d, up in dn_rows
        ],
    })


@api_v1_bp.route("/forum", methods=["GET", "POST"])
def forum_list_api():
    if request.method == "GET":
        threads = (
            ForumThread.query.order_by(ForumThread.last_activity_at.desc())
            .limit(60)
            .all()
        )
        return jsonify({
            "ok": True,
            "threads": [
                {
                    "id": t.id,
                    "title": t.title,
                    "body": t.body,
                    "author_username": t.author.username if t.author else "unknown",
                    "created_at": _iso(t.created_at),
                    "last_activity_at": _iso(t.last_activity_at),
                    "reply_count": int(t.reply_count),
                }
                for t in threads
            ],
        })

    user = get_api_user()
    if not user:
        return jsonify({"ok": False, "error": "Authentication required"}), 401
    if user.is_banned():
        return jsonify({"ok": False, "error": "Banned users cannot post."}), 403

    data = request.get_json(silent=True) or {}
    title = (data.get("title") or "").strip()[:200]
    body = (data.get("body") or "").strip()
    if not title or not body:
        return jsonify({"ok": False, "error": "Title and body are required."}), 400

    now = datetime.utcnow()
    t = ForumThread(title=title, body=body, user_id=user.id, created_at=now, last_activity_at=now)
    db.session.add(t)
    db.session.commit()
    return jsonify({
        "ok": True,
        "thread": {
            "id": t.id,
            "title": t.title,
            "body": t.body,
            "author_username": user.username,
            "created_at": _iso(t.created_at),
            "last_activity_at": _iso(t.last_activity_at),
            "reply_count": 0,
        },
    }), 201


@api_v1_bp.route("/forum/<int:thread_id>", methods=["GET"])
def forum_thread_api(thread_id: int):
    t = ForumThread.query.get(thread_id)
    if not t:
        return jsonify({"ok": False, "error": "Thread not found"}), 404
    replies = (
        ForumReply.query.filter_by(thread_id=t.id)
        .order_by(ForumReply.created_at.asc(), ForumReply.id.asc())
        .all()
    )
    return jsonify({
        "ok": True,
        "thread": {
            "id": t.id,
            "title": t.title,
            "body": t.body,
            "author_username": t.author.username if t.author else "unknown",
            "created_at": _iso(t.created_at),
            "last_activity_at": _iso(t.last_activity_at),
            "reply_count": len(replies),
        },
        "replies": [
            {
                "id": r.id,
                "body": r.body,
                "author_username": r.author.username if r.author else "unknown",
                "created_at": _iso(r.created_at),
                "quoted_reply": (
                    {
                        "id": r.quoted_reply.id,
                        "author_username": r.quoted_reply.author.username if r.quoted_reply.author else "unknown",
                        "body": (r.quoted_reply.body or "")[:240],
                    }
                    if r.quoted_reply
                    else None
                ),
            }
            for r in replies
        ],
    })


@api_v1_bp.route("/forum/<int:thread_id>/replies", methods=["POST"])
@api_auth_required()
def forum_reply_api(thread_id: int):
    user = get_api_user()
    t = ForumThread.query.get(thread_id)
    if not t:
        return jsonify({"ok": False, "error": "Thread not found"}), 404

    data = request.get_json(silent=True) or {}
    body = (data.get("body") or "").strip()
    if not body:
        return jsonify({"ok": False, "error": "Reply body cannot be empty"}), 400

    quoted_id = data.get("quoted_reply_id")
    quoted = None
    if quoted_id:
        quoted = ForumReply.query.filter_by(id=int(quoted_id), thread_id=t.id).first()

    now = datetime.utcnow()
    reply = ForumReply(
        body=body,
        user_id=user.id,
        thread_id=t.id,
        quoted_reply_id=quoted.id if quoted else None,
        created_at=now,
    )
    t.last_activity_at = now
    db.session.add(reply)
    db.session.commit()
    return jsonify({
        "ok": True,
        "reply": {
            "id": reply.id,
            "body": reply.body,
            "author_username": user.username,
            "created_at": _iso(reply.created_at),
            "quoted_reply": None,
        },
    }), 201


@api_v1_bp.route("/site/info", methods=["GET"])
def site_info_api():
    settings = SiteSettings.get()
    min_v, cur_v = get_sync_bounds(db.session.connection())
    db.session.commit()
    return jsonify({
        "ok": True,
        "site_name": "Banned From Heaven",
        "canonical_host": current_app.config.get("CANONICAL_HOST", "bannedfromheaven.com"),
        "media": _media_config(),
        "pinned": {
            "enabled": bool(settings.pinned_enabled),
            "title": settings.pinned_title or "",
            "body": settings.pinned_body or "",
        },
        "marquee": {
            "enabled": bool(settings.marquee_enabled),
            "items": settings.get_marquee_items(),
        },
        "rate_limits": {
            "max_jokes_per_hour": int(settings.max_jokes_per_hour or 0),
            "max_jokes_per_day": int(settings.max_jokes_per_day or 0),
        },
        "sync": {
            "version": cur_v,
            "version_tag": format_version(cur_v),
            "min_event_version": min_v,
        },
    })
