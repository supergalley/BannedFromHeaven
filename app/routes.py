from .joke_formatting import prepare_joke_body
# app/routes.py
import base64
import bleach
import os
import secrets
import shutil
import subprocess
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from flask import (
    Blueprint,
    Response,
    render_template,
    request,
    redirect,
    url_for,
    flash,
    jsonify,
    current_app,
    send_from_directory,
    abort,
    make_response,
)
from flask_login import login_required, current_user
from functools import wraps
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
from sqlalchemy import desc, or_, and_, func, case, text
from sqlalchemy.orm import joinedload, selectinload
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm.exc import StaleDataError
from werkzeug.utils import secure_filename
from . import db
from .message_images import image_folder, limit_message_upload, save_message
from .models import (
    Joke,
    JokeDraft,
    Comment,
    Category,
    Subcategory,
    Vote,
    ForumThread,
    ForumReply,
    User,
    SiteSettings,
    Message,
    MessageImage,
    MessageBlock,
    PageView,
    QuarantinedJoke,
    AdminNotification,
    JokeCommentReaction,
    REACTION_TYPES,
    ArchivedJoke,
)

MAX_JOKE_DRAFTS_PER_USER = 25
VALID_SUBMIT_TYPES = frozenset({"joke", "meme", "clip"})
SUBMIT_TYPE_COOKIE = "submit_joke_type"
SUBMIT_TYPE_MAX_AGE = 60 * 60 * 24 * 365  # 1 year
from PIL import Image, ImageOps
from io import BytesIO

# Safe HTML for admins/mods (no script/iframe/forms/event handlers)
ALLOWED_TAGS = [
    "b",
    "strong",
    "i",
    "em",
    "u",
    "s",
    "strike",
    "sub",
    "sup",
    "br",
    "hr",
    "p",
    "div",
    "span",
    "blockquote",
    "code",
    "pre",
    "ul",
    "ol",
    "li",
    "a",
    "img",
    "h1",
    "h2",
    "h3",
    "h4",
    "table",
    "thead",
    "tbody",
    "tr",
    "th",
    "td",
    "mark",
]
ALLOWED_ATTRS = {
    "a": ["href", "title", "target", "rel"],
    "img": ["src", "alt", "title", "width", "height"],
    "td": ["colspan", "rowspan"],
    "th": ["colspan", "rowspan"],
    "*": ["class"],
}
ALLOWED_PROTOCOLS = [
    "http",
    "https",
    "mailto",
]  # note: /static/... has no scheme, that's fine

# Tags that never need a closer
_HTML_VOID_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)

def get_max_clip_size_mb():
    return int(os.environ.get("MAX_CLIP_SIZE", "150"))

def get_max_clip_length_seconds():
    return int(os.environ.get("MAX_CLIP_LENGTH", "90"))

def human_clip_length(seconds):
    seconds = int(seconds)
    if seconds % 60 == 0:
        return f"{seconds // 60} min"
    return f"{seconds} seconds"

def user_can_post_html(user) -> bool:
    """Admins and moderators may use a sanitized HTML subset in jokes/comments."""
    if not user or not getattr(user, "is_authenticated", False):
        # Some callers pass a User ORM object without Flask-Login mixin flags
        pass
    if not user:
        return False
    return bool(getattr(user, "is_admin", False) or getattr(user, "is_moderator", False))


def autoclose_html_tags(html: str) -> str:
    """
    Close any still-open tags so markup cannot bleed outside its container.
    Preserves void tags; ignores malformed closer order best-effort.
    """
    if not html:
        return html
    import re

    token_re = re.compile(
        r"<!--.*?-->|</\s*([a-zA-Z][\w:-]*)\s*>|<\s*([a-zA-Z][\w:-]*)(\s[^>]*)?>",
        re.DOTALL,
    )
    stack: list[str] = []
    for m in token_re.finditer(html):
        raw = m.group(0)
        if raw.startswith("<!--"):
            continue
        if raw.startswith("</"):
            name = (m.group(1) or "").lower()
            if name in stack:
                while stack:
                    top = stack.pop()
                    if top == name:
                        break
            continue
        name = (m.group(2) or "").lower()
        rest = m.group(3) or ""
        if name in _HTML_VOID_TAGS or rest.rstrip().endswith("/"):
            continue
        stack.append(name)
    if not stack:
        return html
    return html + "".join(f"</{t}>" for t in reversed(stack))


def sanitize_admin_html(raw: str) -> str:
    """
    Sanitize staff HTML: allow useful formatting, strip scripts/handlers/etc,
    then auto-close any tags the author left open.
    """
    from bleach.sanitizer import Cleaner

    cleaner = Cleaner(
        tags=ALLOWED_TAGS,
        attributes=ALLOWED_ATTRS,
        protocols=ALLOWED_PROTOCOLS,
        strip=True,
    )
    cleaned = cleaner.clean(raw or "")
    cleaned = autoclose_html_tags(cleaned)
    # Also prevent <a target=_blank> tabnabbing if you allow target
    cleaned = cleaned.replace(
        'target="_blank"', 'target="_blank" rel="noopener noreferrer"'
    )
    # Belt-and-braces: strip any leftover event-handler attributes bleach missed
    import re

    cleaned = re.sub(
        r"\son[a-z]+\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s>]+)",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    return cleaned


def maybe_sanitize_post_html(raw: str, user) -> str:
    """Apply staff HTML sanitization when allowed; otherwise leave plain text."""
    text = raw if raw is not None else ""
    if user_can_post_html(user):
        return sanitize_admin_html(text)
    return text


# Joke.salute_to is String(32)
SALUTE_TO_MAX_LEN = 32


def normalize_salute_to(raw, actor_username=None):
    """
    Clean a Salute To value for storage.
    - empty -> None (remove credit)
    - matches actor username -> None (block accidental self-salute / autofill)
    - matches a site user -> that username (canonical casing)
    - otherwise free text, truncated to column length
    """
    salute_to = (raw or "").strip()
    if not salute_to:
        return None
    if actor_username and salute_to.lower() == (actor_username or "").lower():
        return None
    salute_user = User.query.filter(
        func.lower(User.username) == salute_to.lower()
    ).first()
    if salute_user:
        return salute_user.username
    return salute_to[:SALUTE_TO_MAX_LEN]


main_bp = Blueprint("main", __name__)

def moderation_notification_queries():
    from .models import JokeDupePair, ModerationAcknowledgement

    def unseen(model, kind):
        ids = db.session.query(ModerationAcknowledgement.finding_id).filter_by(kind=kind)
        return model.query.filter(~model.id.in_(ids))

    return (unseen(Joke, "review").filter_by(review_status="pending", is_quarantined=False),
            pending_duplicate_queue().filter(~JokeDupePair.id.in_(
                db.session.query(ModerationAcknowledgement.finding_id).filter_by(kind="duplicate"))))


def pending_duplicate_queue():
    from .models import JokeDupePair
    quarantined = db.session.query(Joke.id).filter(Joke.is_quarantined.is_(True))
    return JokeDupePair.query.filter(
        JokeDupePair.status == "pending",
        or_(JokeDupePair.score >= 0.75,
            and_(JokeDupePair.score >= 0.72, JokeDupePair.detail == "User confirmed original on submit")),
        ~JokeDupePair.joke_older_id.in_(quarantined),
        ~JokeDupePair.joke_newer_id.in_(quarantined),
    )


@main_bp.app_context_processor
def inject_pending_review_count():
    counts = dict(pending_review_count=0, pending_dupe_count=0,
                  pending_dupe_high_count=0, pending_dupe_medium_count=0)
    if current_user.is_authenticated and (current_user.is_admin or current_user.is_moderator):
        from .models import JokeDupePair
        reviews, duplicates = moderation_notification_queries()
        counts.update(pending_review_count=reviews.count(), pending_dupe_count=duplicates.count(),
                      pending_dupe_high_count=duplicates.filter(JokeDupePair.score >= 0.90).count(),
                      pending_dupe_medium_count=duplicates.filter(JokeDupePair.score < 0.90).count())
    return counts


def _uploads_serializer():
    return URLSafeTimedSerializer(
        current_app.config.get("SECRET_KEY", ""), salt="bfh-uploads"
    )

def _require_uploads_secret():
    expected = (current_app.config.get("UPLOADS_SHARED_SECRET") or "").strip()
    if not expected:
        abort(500, "UPLOADS_SHARED_SECRET not configured")
    got = (request.headers.get("X-BFH-Uploads-Secret") or "").strip()
    if got != expected:
        abort(403)


def process_meme_image(file_storage, *, upload_folder=None):
    if not file_storage or file_storage.filename == "":
        raise ValueError("Please upload an image for a meme.")

    from .media_validation import MAX_IMAGE_BYTES, sanitize_animated_gif, scan_image_bytes

    file_storage.stream.seek(0)
    raw = file_storage.stream.read(MAX_IMAGE_BYTES + 1)
    fmt, is_animated = scan_image_bytes(raw)
    is_gif = fmt == "GIF"

    upload_folder = upload_folder or current_app.config["UPLOAD_FOLDER"]
    os.makedirs(upload_folder, exist_ok=True)

    now = datetime.utcnow()
    base = now.strftime("%y%m%d %H.%M.%S")
    rand_two_digits = f"{secrets.randbelow(100):02d}"

    # -------------------------
    # Animated GIF: re-encode via Pillow to strip polyglot/comment payloads
    # -------------------------
    if is_gif and is_animated:
        clean_gif = sanitize_animated_gif(raw)
        filename = f"{base} {rand_two_digits}.gif"
        final_path = os.path.join(upload_folder, filename)
        with open(final_path, "wb") as f:
            f.write(clean_gif)
        return filename

    # -------------------------
    # Static GIF / JPEG / PNG / WebP: re-encode to clean JPEG (strips EXIF)
    # -------------------------
    with Image.open(BytesIO(raw)) as img:
        img = ImageOps.exif_transpose(img)
        img = img.convert("RGB")
        img.thumbnail((1024, 1024))

        filename = f"{base} {rand_two_digits}.jpg"
        final_path = os.path.join(upload_folder, filename)

        target_size = 200 * 1024
        quality = 85
        last = None

        while quality >= 40:
            buf = BytesIO()
            img.save(buf, format="JPEG", optimize=True, quality=quality)
            last = buf
            if buf.tell() <= target_size:
                break
            quality -= 5

        with open(final_path, "wb") as f:
            f.write(last.getvalue())

    return filename


def _low_priority_cmd(cmd: list[str]) -> list[str]:
    """Prefix heavy background commands (ffmpeg) with low CPU and I/O priority."""
    prefix: list[str] = []
    if shutil.which("ionice"):
        prefix.extend(["ionice", "-c", "2", "-n", "7"])
    if shutil.which("nice"):
        prefix.extend(["nice", "-n", "19"])
    return prefix + list(cmd)


def process_clip_video(file_storage, max_seconds=None, max_mb=None, *, clips_folder=None, thumbs_folder=None, temp_folder="/data"):
    if max_seconds is None:
        max_seconds = get_max_clip_length_seconds()
    if max_mb is None:
        max_mb = get_max_clip_size_mb()

    if not file_storage or file_storage.filename == "":
        raise ValueError("Please upload a video clip.")

    # Basic filename safety
    original = secure_filename(file_storage.filename)
    ext = os.path.splitext(original)[1].lower()

    # Save upload to a temp file inside /data (persistent mount, also avoids /tmp perms surprises)
    temp_in = os.path.join(temp_folder, f"upload_{secrets.token_hex(8)}{ext}")
    file_storage.save(temp_in)

    # Validate magic bytes & container/streams via ffprobe before invoking ffmpeg
    try:
        from .media_validation import scan_video_file
        scan_video_file(temp_in, max_mb=max_mb)
    except ValueError:
        try:
            os.remove(temp_in)
        except OSError:
            pass
        raise

    # Output filenames
    out_name = f"clip_{secrets.token_hex(12)}.mp4"
    thumb_name = f"clip_{secrets.token_hex(12)}.jpg"
    out_path = os.path.join(clips_folder or current_app.config["CLIPS_FOLDER"], out_name)
    thumb_path = os.path.join(thumbs_folder or current_app.config["CLIP_THUMBS_FOLDER"], thumb_name)

    # Target bitrate math:
    # 25 MB for 60s => ~3.3 Mbps total. Leave some for audio.
    max_bits = max_mb * 1024 * 1024 * 8
    target_total_bps = int(max_bits / max_seconds)  # ~3_333_333
    audio_bps = 128_000
    video_bps = max(300_000, target_total_bps - audio_bps)  # keep sane minimum

    # Encode to MP4 (H.264 + AAC), capped duration, scaled down if huge, metadata stripped
    cmd = [
        "ffmpeg",
        "-y",
        "-protocol_whitelist",
        "file,pipe",
        "-i",
        temp_in,
        "-map_metadata",
        "-1",
        "-t",
        str(max_seconds),
        "-vf",
        "scale='min(1280,iw)':-2",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-b:v",
        str(video_bps),
        "-maxrate",
        str(video_bps),
        "-bufsize",
        str(video_bps * 2),
        "-c:a",
        "aac",
        "-b:a",
        str(audio_bps),
        "-movflags",
        "+faststart",
        out_path,
    ]

    try:
        r = subprocess.run(
            _low_priority_cmd(cmd), capture_output=True, text=True, check=True, timeout=180
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        # Clean up temp input
        try:
            os.remove(temp_in)
        except Exception:
            pass
        err_msg = e.stderr[-400:] if getattr(e, "stderr", None) else "Video encoding timed out."
        raise ValueError(f"Video processing failed: {err_msg}")

    # Generate thumbnail at 1s
    thumb_cmd = [
        "ffmpeg",
        "-y",
        "-protocol_whitelist",
        "file,pipe",
        "-ss",
        "00:00:01",
        "-i",
        out_path,
        "-vframes",
        "1",
        "-q:v",
        "3",
        thumb_path,
    ]
    try:
        subprocess.run(
            _low_priority_cmd(thumb_cmd), capture_output=True, text=True, check=True, timeout=30
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        thumb_name = None  # not fatal

    # Final size check (hard fail if still too big)
    size_bytes = os.path.getsize(out_path)
    if size_bytes > max_mb * 1024 * 1024:
        # You can choose to re-encode more aggressively instead.
        os.remove(out_path)
        if thumb_name:
            try:
                os.remove(thumb_path)
            except:
                pass
        try:
            os.remove(temp_in)
        except:
            pass
        raise ValueError(
            "Clip is still over 25MB after encoding. Use a shorter/simpler clip."
        )

    # Duration (optional, cheap: just assume max_seconds for now)
    duration = max_seconds

    # Clean temp upload
    try:
        os.remove(temp_in)
    except:
        pass

    return out_name, thumb_name, duration, size_bytes


def _safe_unlink_upload(filename: str | None, folder_key: str) -> None:
    """Delete a media file under a known config folder if it exists."""
    if not filename:
        return
    name = os.path.basename(str(filename).strip())
    if not name or name in (".", "..") or "/" in name or "\\" in name:
        return
    folder = current_app.config.get(folder_key) or ""
    if not folder:
        return
    path = os.path.join(folder, name)
    try:
        if os.path.isfile(path):
            os.remove(path)
    except OSError:
        pass


def delete_draft_media_files(draft: JokeDraft) -> None:
    """Remove draft-owned media from disk (not used after publish)."""
    if draft.image_filename:
        _safe_unlink_upload(draft.image_filename, "UPLOAD_FOLDER")
    if draft.video_filename:
        _safe_unlink_upload(draft.video_filename, "CLIPS_FOLDER")
    if draft.video_thumb:
        _safe_unlink_upload(draft.video_thumb, "CLIP_THUMBS_FOLDER")


def get_user_draft(draft_id: int, user_id: int) -> JokeDraft | None:
    if not draft_id:
        return None
    return JokeDraft.query.filter_by(id=draft_id, user_id=user_id).first()


def list_user_drafts(user_id: int):
    return (
        JokeDraft.query.filter_by(user_id=user_id)
        .order_by(JokeDraft.updated_at.desc(), JokeDraft.id.desc())
        .all()
    )


def discard_joke_draft(draft: JokeDraft, *, delete_media: bool = True) -> None:
    if delete_media:
        delete_draft_media_files(draft)
    db.session.delete(draft)


def apply_draft_media_replacement(
    draft: JokeDraft,
    *,
    joke_type: str,
    image_filename: str | None = None,
    video_filename: str | None = None,
    video_thumb: str | None = None,
    video_duration=None,
    video_size=None,
) -> None:
    """
    Attach newly processed media to a draft, removing previous files of that type.
    """
    if joke_type == "meme" and image_filename:
        if draft.image_filename and draft.image_filename != image_filename:
            _safe_unlink_upload(draft.image_filename, "UPLOAD_FOLDER")
        draft.image_filename = image_filename
        # Clear clip fields if switching type later handled separately
    elif joke_type == "clip" and video_filename:
        if draft.video_filename and draft.video_filename != video_filename:
            _safe_unlink_upload(draft.video_filename, "CLIPS_FOLDER")
        if draft.video_thumb and draft.video_thumb != video_thumb:
            _safe_unlink_upload(draft.video_thumb, "CLIP_THUMBS_FOLDER")
        draft.video_filename = video_filename
        draft.video_thumb = video_thumb
        draft.video_duration = video_duration
        draft.video_size = video_size


def set_draft_type(draft: JokeDraft, joke_type: str) -> None:
    """Switch draft type and drop media that no longer applies."""
    prev = (draft.joke_type or "joke").strip().lower()
    jt = (joke_type or "joke").strip().lower()
    if jt not in VALID_SUBMIT_TYPES:
        jt = "joke"
    if prev == jt:
        draft.joke_type = jt
        return
    if prev == "meme" and jt != "meme":
        _safe_unlink_upload(draft.image_filename, "UPLOAD_FOLDER")
        draft.image_filename = None
    if prev == "clip" and jt != "clip":
        _safe_unlink_upload(draft.video_filename, "CLIPS_FOLDER")
        _safe_unlink_upload(draft.video_thumb, "CLIP_THUMBS_FOLDER")
        draft.video_filename = None
        draft.video_thumb = None
        draft.video_duration = None
        draft.video_size = None
    draft.joke_type = jt


def moderator_required(view):
    @wraps(view)
    @login_required
    def wrapped(*args, **kwargs):
        if not current_user.is_authenticated:
            abort(403)
        if not (current_user.is_admin or getattr(current_user, "is_moderator", False)):
            abort(403)
        return view(*args, **kwargs)

    return wrapped

def approved_jokes_query(include_auth_only: bool | None = None):
    q = Joke.query.filter_by(review_status="approved", is_quarantined=False)
    if include_auth_only is None:
        include_auth_only = bool(getattr(current_user, "is_authenticated", False))
    if not include_auth_only:
        q = q.filter(Joke.joke_auth_users_only.is_(False))
    return q

def choose_best_time_range(base_query, min_results: int = 10):
    """
    Try today → week → month → all until we get at least min_results.
    Returns (query_with_filter, chosen_time_range_string).
    """
    for tr in ("today", "week", "month", "all"):
        q = apply_time_filter(base_query, tr)
        # Only need to know if there are at least min_results
        count = q.limit(min_results).count()
        if count >= min_results or tr == "all":
            return q, tr

    # Fallback, shouldn't really happen
    return base_query, "all"


def expand_time_range_if_sparse(
    base_query,
    time_range: str,
    min_results: int = 3,
):
    """
    For sparse feeds (especially clips): widen the requested window only as far
    as needed, without rewriting cookies server-side.

      today  → week  → month   (stop; no auto jump to all)
      week   → month
      month / all → unchanged

    Returns (query_with_filter, chosen_time_range).
    """
    ladders = {
        "today": ("today", "week", "month"),
        "week": ("week", "month"),
        "month": ("month",),
        "all": ("all",),
    }
    steps = ladders.get(time_range) or (time_range,)
    chosen = steps[-1]
    query = apply_time_filter(base_query, chosen)
    for tr in steps:
        q = apply_time_filter(base_query, tr)
        if q.limit(min_results).count() >= min_results:
            return q, tr
        chosen = tr
        query = q
    return query, chosen


@main_bp.route("/terms")
@main_bp.route("/rules")
@main_bp.route("/terms-and-conditions")
def terms_and_conditions():
    """Public Rules, Terms & Conditions (cookie notice / legal)."""
    return render_template(
        "terms.html",
        noindex=False,
        canonical_url=url_for("main.terms_and_conditions", _external=True),
        skip_cookie_consent=True,
        meta_description=(
            "Rules, Terms & Conditions for BannedFromHeaven.com — "
            "community guidelines, cookies, and acceptable use."
        ),
        og_title="Rules, Terms & Conditions – BannedFromHeaven.com",
    )


@main_bp.route("/robots.txt")
def robots_txt():
    # This uses ProxyFix + Traefik forwarded headers, so it should come out as https://<current-host>/sitemap.xml
    sitemap_url = url_for("main.sitemap", _external=True)

    robots = "\n".join(
        [
            "User-agent: *",
            "Allow: /",
            "Disallow: /cdn-cgi/",
            "",
            f"Sitemap: {sitemap_url}",
            "",
        ]
    )

    return Response(robots, mimetype="text/plain")


@main_bp.route("/about")
def about_redirect():
    """Permanent 301 redirect for legacy or crawled /about links to terms/rules."""
    return redirect(url_for("main.terms_and_conditions"), code=301)


@main_bp.route("/cdn-cgi/<path:dummy>")
@main_bp.route("/cdn-cgi/")
def cdn_cgi_stub(dummy=""):
    """Explicitly respond 410 Gone if crawlers attempt to index Cloudflare CDN paths."""
    abort(410)


def apply_time_filter(query, time_range: str):
    now = datetime.utcnow()

    if time_range == "today":
        # Rolling 24 hours instead of midnight
        start = now - timedelta(hours=24)
        return query.filter(Joke.created_at >= start)

    elif time_range == "week":
        start = now - timedelta(days=7)
        return query.filter(Joke.created_at >= start)

    elif time_range == "month":
        start = now - timedelta(days=30)
        return query.filter(Joke.created_at >= start)

    # 'all' → no filter
    return query


FEED_SORT_COOKIE = "feed_sort"
FEED_SORT_MAX_AGE = 60 * 60 * 24 * 365  # 1 year
VALID_FEED_SORTS = frozenset({"best", "newest"})
FEED_RANGE_COOKIE = "feed_range"
VALID_FEED_RANGES = frozenset({"today", "week", "month", "all"})
FEED_PAGE_SIZE = 50
FEED_MAX_SHOW = 2000  # hard cap so "More..." can't pull the whole DB by accident


def resolve_feed_range() -> str | None:
    """
    Prefer ?range=…, else session feed_range cookie, else None (auto-widen).
    """
    val = (request.args.get("range") or "").strip().lower()
    if val in VALID_FEED_RANGES:
        return val
    val = (request.cookies.get(FEED_RANGE_COOKIE) or "").strip().lower()
    if val in VALID_FEED_RANGES:
        return val
    return None


def resolve_feed_sort() -> str:
    """
    Prefer ?sort=…, else long-lived feed_sort cookie, default 'newest'.
    """
    sort = (request.args.get("sort") or "").strip().lower()
    if sort not in VALID_FEED_SORTS:
        sort = (request.cookies.get(FEED_SORT_COOKIE) or "").strip().lower()
    if sort not in VALID_FEED_SORTS:
        sort = "newest"
    return sort


def resolve_feed_show() -> int:
    """How many cards to show (grows by FEED_PAGE_SIZE via More...)."""
    raw = request.args.get("show")
    try:
        show = int(raw) if raw is not None else FEED_PAGE_SIZE
    except (TypeError, ValueError):
        show = FEED_PAGE_SIZE
    if show < 1:
        show = FEED_PAGE_SIZE
    return min(show, FEED_MAX_SHOW)


def apply_feed_sort(query, sort: str):
    if sort == "newest":
        return query.order_by(Joke.created_at.desc(), Joke.id.desc())
    # best: highest score, newest and id as deterministic tie-breakers
    return query.order_by(Joke.score.desc(), Joke.created_at.desc(), Joke.id.desc())


def fetch_feed_jokes(query, sort: str, show: int, offset: int = 0):
    """
    Return (jokes, has_more). Fetches show+1 rows from offset to detect another page.
    """
    query = apply_feed_sort(query, sort)
    if offset > 0:
        query = query.offset(offset)
    rows = query.options(*feed_relationships()).limit(show + 1).all()
    has_more = len(rows) > show
    visible = rows[:show]
    load_feed_comment_counts(visible)
    return visible, has_more


def _build_feed_base_query(
    mode: str,
    category_name: str | None = None,
    subcategory_name: str | None = None,
):
    if mode == "memes":
        base_query = approved_jokes_query().filter_by(is_meme=True)
    elif mode == "clips":
        base_query = approved_jokes_query().filter_by(is_clip=True)
    else:
        base_query = approved_jokes_query().filter_by(is_meme=False, is_clip=False)

    if category_name:
        category = Category.query.filter_by(name=category_name).first()
        if category:
            base_query = base_query.filter_by(category_id=category.id)
    if subcategory_name:
        sub = Subcategory.query.filter_by(name=subcategory_name).first()
        if sub:
            base_query = base_query.filter_by(subcategory_id=sub.id)
    return base_query


def feed_relationships():
    return (joinedload(Joke.author), joinedload(Joke.category), joinedload(Joke.subcategory))


def load_feed_comment_counts(jokes):
    if not jokes:
        return
    counts = dict(db.session.query(Comment.joke_id, func.count(Comment.id))
                  .filter(Comment.joke_id.in_([j.id for j in jokes]))
                  .group_by(Comment.joke_id).all())
    for joke in jokes:
        joke._feed_comment_count = counts.get(joke.id, 0)


def feed_vote_map(jokes):
    vote_map = {}
    if current_user.is_authenticated and jokes:
        joke_ids = [j.id for j in jokes]
        votes = Vote.query.filter(
            Vote.user_id == current_user.id,
            Vote.joke_id.in_(joke_ids),
        ).all()
        vote_map = {v.joke_id: v.value for v in votes}
    return vote_map


def feed_vote_tallies(jokes):
    """
    Per-joke counts of vote *types* (not score):
      super = value 2, up = value 1, down = value -1
    One grouped query for the whole page — safe for feed size.
    """
    empty = {"super": 0, "up": 0, "down": 0}
    if not jokes:
        return {}
    joke_ids = [j.id for j in jokes]
    out = {jid: dict(empty) for jid in joke_ids}
    rows = (
        db.session.query(
            Vote.joke_id,
            func.coalesce(func.sum(case((Vote.value == 2, 1), else_=0)), 0),
            func.coalesce(func.sum(case((Vote.value == 1, 1), else_=0)), 0),
            func.coalesce(func.sum(case((Vote.value == -1, 1), else_=0)), 0),
        )
        .filter(Vote.joke_id.in_(joke_ids))
        .group_by(Vote.joke_id)
        .all()
    )
    for jid, n_super, n_up, n_down in rows:
        out[int(jid)] = {
            "super": int(n_super or 0),
            "up": int(n_up or 0),
            "down": int(n_down or 0),
        }
    return out


def joke_vote_tallies(joke_id: int) -> dict:
    class _J:
        def __init__(self, i):
            self.id = i

    return feed_vote_tallies([_J(joke_id)]).get(
        joke_id, {"super": 0, "up": 0, "down": 0}
    )


def feed_24h_counts() -> dict:
    """Approved posts created in the last rolling 24 hours, by type."""
    from .public_cache import FEED_24H_COUNTS_TTL, get_or_compute

    include_auth_only = bool(getattr(current_user, "is_authenticated", False))

    def _compute():
        cutoff = datetime.utcnow() - timedelta(hours=24)
        q = db.session.query(
            func.coalesce(
                func.sum(
                    case(
                        (and_(Joke.is_meme.is_(False), Joke.is_clip.is_(False)), 1),
                        else_=0,
                    )
                ),
                0,
            ),
            func.coalesce(func.sum(case((Joke.is_meme.is_(True), 1), else_=0)), 0),
            func.coalesce(func.sum(case((Joke.is_clip.is_(True), 1), else_=0)), 0),
        ).filter(
            Joke.review_status == "approved",
            Joke.is_quarantined.is_(False),
            Joke.created_at >= cutoff,
        )
        if not include_auth_only:
            q = q.filter(Joke.joke_auth_users_only.is_(False))
        jokes_n, memes_n, clips_n = q.one()
        return {
            "jokes": int(jokes_n or 0),
            "memes": int(memes_n or 0),
            "clips": int(clips_n or 0),
        }

    return dict(
        get_or_compute(
            ("feed_24h_counts", include_auth_only), FEED_24H_COUNTS_TTL, _compute
        )
    )


def render_feed(template_name: str, *, sort: str, **context):
    """Render a feed page and refresh the long-lived sort cookie."""
    if "count_24h" not in context:
        context["count_24h"] = feed_24h_counts()
    # Mode-specific SEO defaults (views may still override)
    mode = context.get("mode") or "jokes"
    if "meta_description" not in context:
        if mode == "memes":
            context["meta_description"] = (
                "Sickipedia style memes and dark humour images on "
                "BannedFromHeaven.com."
            )
            context["og_title"] = (
                "Memes – Sickipedia Style Dark Humour | BannedFromHeaven.com"
            )
        elif mode == "clips":
            context["meta_description"] = (
                "Sickipedia style video clips and dark humour on "
                "BannedFromHeaven.com."
            )
            context["og_title"] = (
                "Clips – Sickipedia Style Dark Humour | BannedFromHeaven.com"
            )
        else:
            context["meta_description"] = (
                "Sickipedia style jokes, dark humour and offensive comedy on "
                "BannedFromHeaven.com."
            )
            context["og_title"] = (
                "Sickipedia Style Jokes & Dark Humour | BannedFromHeaven.com"
            )
        context["og_description"] = context["meta_description"]
    resp = make_response(render_template(template_name, sort=sort, **context))
    resp.set_cookie(
        FEED_SORT_COOKIE,
        sort,
        max_age=FEED_SORT_MAX_AGE,
        samesite="Lax",
        secure=True,
        httponly=False,
        path="/",
    )
    url_range = (request.args.get("range") or "").strip().lower()
    if url_range in VALID_FEED_RANGES:
        resp.set_cookie(
            FEED_RANGE_COOKIE,
            url_range,
            samesite="Lax",
            secure=True,
            httponly=False,
            path="/",
        )
    return resp


@main_bp.route("/jokes/<int:joke_id>/delete", methods=["POST"])
@login_required
def delete_joke(joke_id):
    joke = Joke.query.get_or_404(joke_id)

    # Only author or admin can delete
    if not (current_user.is_admin or current_user.id == joke.user_id):
        abort(403)

    author = joke.author

    # Undo reputation from all votes on this joke, then delete the vote rows.
    votes = Vote.query.filter_by(joke_id=joke.id).all()
    for v in votes:
        if author is not None:
            author.reputation = (author.reputation or 0) - (v.value or 0)
        db.session.delete(v)

    # Comment reactions first (FK to comments), then comments
    comments = Comment.query.filter_by(joke_id=joke.id).all()
    if comments:
        comment_ids = [c.id for c in comments]
        JokeCommentReaction.query.filter(
            JokeCommentReaction.comment_id.in_(comment_ids)
        ).delete(synchronize_session=False)
        Comment.query.filter(Comment.id.in_(comment_ids)).delete(
            synchronize_session=False
        )

    # Related rows with NOT NULL joke_id: must DELETE (not null FK).
    # Use ORM deletes so the identity map matches the DB (bulk delete with
    # synchronize_session=False left managed rows that SQLAlchemy then tried
    # to UPDATE joke_id=NULL → IntegrityError).
    from .models import JokeCommentRead, JokeFollow, JokeDupePair

    for row in QuarantinedJoke.query.filter_by(joke_id=joke.id).all():
        db.session.delete(row)
    for row in JokeCommentRead.query.filter_by(joke_id=joke.id).all():
        db.session.delete(row)
    for row in JokeFollow.query.filter_by(joke_id=joke.id).all():
        db.session.delete(row)

    AdminNotification.query.filter_by(target_joke_id=joke.id).update(
        {AdminNotification.target_joke_id: None},
        synchronize_session=False,
    )

    pending = JokeDupePair.query.filter(
        JokeDupePair.status == "pending",
        or_(
            JokeDupePair.joke_older_id == joke.id,
            JokeDupePair.joke_newer_id == joke.id,
        ),
    ).all()
    for p in pending:
        p.status = "not_dupe"
        p.detail = ((p.detail or "") + " [auto-closed: joke deleted]").strip()
        p.reviewed_at = datetime.utcnow()

    deleted_id = joke.id
    media_snap = (joke.id, joke.image_filename, joke.video_filename, joke.video_thumb)
    db.session.delete(joke)
    db.session.commit()

    from types import SimpleNamespace
    from .media_storage import delete_joke_media
    delete_joke_media(
        SimpleNamespace(
            id=media_snap[0],
            image_filename=media_snap[1],
            video_filename=media_snap[2],
            video_thumb=media_snap[3],
        )
    )

    try:
        from .embed_outbox import enqueue_joke_delete

        enqueue_joke_delete(joke_id=deleted_id)
    except Exception:
        current_app.logger.exception("embed outbox delete enqueue failed for %s", deleted_id)

    flash("Post deleted.", "success")
    return redirect(url_for("main.index"))


@main_bp.route("/jokes/<int:joke_id>/edit", methods=["GET", "POST"])
@login_required
def edit_joke(joke_id):
    joke = Joke.query.get_or_404(joke_id)

    # Only author or admin can edit
    if not (current_user.is_admin or current_user.id == joke.user_id):
        abort(403)

    if request.method == "POST":
        cropped_image = request.files.get("cropped_image")
        new_image_filename = None
        if cropped_image and cropped_image.filename:
            # Validate before changing any existing post fields or image reference.
            if not joke.is_meme or not joke.image_filename:
                abort(400)
            try:
                new_image_filename = process_meme_image(cropped_image)
            except ValueError as exc:
                flash(str(exc), "danger")
                categories = Category.query.order_by(Category.name).all()
                return render_template(
                    "edit_joke.html", joke=joke, categories=categories,
                    subcategories_by_category=subcategories_by_category_map(categories),
                ), 400
        body = request.form.get("body", "")
        body, body_format = prepare_joke_body(body, request.form.get("body_format"), current_user)
        body = body.replace("\r\n", "\n")
        body = body.replace("\u00a0", " ")  # NBSP --> Normal Space
        body = body.lstrip()
        joke.body = body
        joke.body_format = body_format

        # Update category / subcategory if provided
        cat_id, sub_id = resolve_category_subcategory(
            request.form.get("category_id"),
            request.form.get("subcategory_id"),
        )
        joke.category_id = cat_id
        joke.subcategory_id = sub_id

        # Optionally switch joke/meme flag
        kind = request.form.get("type", "joke")
        joke.is_meme = kind == "meme"

        # Add / edit / clear Salute To (empty field removes it)
        joke.salute_to = normalize_salute_to(
            request.form.get("salute_to", ""),
            actor_username=current_user.username,
        )

        if current_user.is_admin or getattr(current_user, "is_moderator", False):
            joke.joke_auth_users_only = bool(request.form.get("joke_auth_users_only"))

        if new_image_filename:
            joke.image_filename = new_image_filename
            joke.is_meme = True

        from .duplicates import flag_local_text_duplicates
        flag_local_text_duplicates(joke)

        db.session.commit()
        return redirect(url_for("main.joke_detail", joke_id=joke.id))

    categories = Category.query.order_by(Category.name).all()
    return render_template(
        "edit_joke.html",
        joke=joke,
        categories=categories,
        subcategories_by_category=subcategories_by_category_map(categories),
    )

@main_bp.route("/api/users/salute-search")
@login_required
def salute_user_search():
    q = (request.args.get("q") or "").strip()
    if len(q) < 3:
        return jsonify({"ok": True, "users": []})
    users = (
        User.query
        .filter(
            User.username.ilike(f"{q}%"),
            User.id != current_user.id,  # can't salute yourself
        )
        .order_by(User.username.asc())
        .limit(10)
        .all()
    )
    return jsonify({
        "ok": True,
        "users": [u.username for u in users]
    })

@main_bp.route("/comments/<int:comment_id>/edit", methods=["GET", "POST"])
@login_required
def edit_comment(comment_id):
    comment = Comment.query.get_or_404(comment_id)

    # Only author or admin can edit
    if not (current_user.is_admin or current_user.id == comment.user_id):
        abort(403)

    if request.method == "POST":
        body = request.form.get("body", "").strip()
        body = maybe_sanitize_post_html(body, current_user)
        if not body:
            flash("Comment cannot be empty.", "danger")
            return redirect(url_for("main.edit_comment", comment_id=comment.id))

        comment.body = body
        db.session.commit()
        flash("Comment updated.", "success")
        return redirect(url_for("main.joke_detail", joke_id=comment.joke_id))

    return render_template("edit_comment.html", comment=comment)


@main_bp.route("/uploads/<path:filename>")
def uploaded_file(filename):
    return send_from_directory(current_app.config["UPLOAD_FOLDER"], filename)


@main_bp.route("/clips/<path:filename>/download")
def clip_download(filename):
    """Force-download clip (same-origin; works when CLIPS_URL is on media host)."""
    # Register before /clips/<path> so ".../download" is not swallowed as a filename.
    safe_name = os.path.basename(filename) or "clip.mp4"
    return send_from_directory(
        current_app.config["CLIPS_FOLDER"],
        filename,
        as_attachment=True,
        download_name=safe_name,
    )


@main_bp.route("/clips/<path:filename>")
def clip_file(filename):
    return send_from_directory(current_app.config["CLIPS_FOLDER"], filename)


@main_bp.route("/clip_thumbs/<path:filename>")
def clip_thumb(filename):
    return send_from_directory(current_app.config["CLIP_THUMBS_FOLDER"], filename)


@main_bp.route("/api/feed/more")
def feed_more():
    """Return the next slice of feed cards as an HTML fragment inside JSON."""
    mode = (request.args.get("mode") or "jokes").strip().lower()
    if mode not in ("jokes", "memes", "clips"):
        mode = "jokes"

    time_range = (request.args.get("range") or "all").strip().lower()
    if time_range not in ("today", "week", "month", "all"):
        time_range = "all"

    sort = resolve_feed_sort()
    category_name = request.args.get("category") or None
    subcategory_name = request.args.get("subcategory") or None

    try:
        offset = max(0, int(request.args.get("offset", 0)))
    except (TypeError, ValueError):
        offset = 0
    try:
        limit = int(request.args.get("limit", FEED_PAGE_SIZE))
    except (TypeError, ValueError):
        limit = FEED_PAGE_SIZE
    limit = max(1, min(limit, FEED_PAGE_SIZE))

    remaining = max(0, FEED_MAX_SHOW - offset)
    if remaining <= 0:
        resp = jsonify({
            "ok": True,
            "html": "",
            "count": 0,
            "next_offset": offset,
            "has_more": False,
        })
        resp.headers["Cache-Control"] = "private, no-store"
        return resp

    batch_limit = min(limit, remaining)
    base_query = _build_feed_base_query(mode, category_name, subcategory_name)
    query = apply_time_filter(base_query, time_range)
    jokes, has_more_rows = fetch_feed_jokes(query, sort, batch_limit, offset=offset)
    vote_map = feed_vote_map(jokes)
    vote_tallies = feed_vote_tallies(jokes)

    html = render_template(
        "_feed_cards.html",
        jokes=jokes,
        mode=mode,
        vote_map=vote_map,
        vote_tallies=vote_tallies,
        eager_first_n=0,
    )
    next_offset = offset + len(jokes)
    has_more = bool(has_more_rows and next_offset < FEED_MAX_SHOW)

    from .html_compression import compress_public_json

    resp = jsonify({
        "ok": True,
        "html": html,
        "count": len(jokes),
        "next_offset": next_offset,
        "has_more": has_more,
    })
    resp.headers["Cache-Control"] = "private, no-store"
    return compress_public_json(resp)


@main_bp.route("/")
def index():
    # --- Page view counter (coalesced persistent counter) ---
    from .page_views import record_page_view

    page_views = record_page_view("index")
    # Query params (with session-cookie fallback to avoid client double-load)
    requested_range = resolve_feed_range()
    category_name = request.args.get("category", None)  # e.g. "Sex n Shit", "Wordplay"
    subcategory_name = request.args.get("subcategory", None)
    sort = resolve_feed_sort()
    show = resolve_feed_show()

    # Base query: all jokes (not memes)
    base_query = approved_jokes_query().filter_by(is_meme=False, is_clip=False)

    # Optional category filter (by category.name)
    if category_name:
        category = Category.query.filter_by(name=category_name).first()
        if category:
            base_query = base_query.filter_by(category_id=category.id)
    if subcategory_name:
        sub = Subcategory.query.filter_by(name=subcategory_name).first()
        if sub:
            base_query = base_query.filter_by(subcategory_id=sub.id)

    # Time range handling (unchanged logic, applied to filtered base_query)
    valid_ranges = {"today", "week", "month", "all"}
    if requested_range in valid_ranges:
        time_range = requested_range
        query = apply_time_filter(base_query, time_range)
    else:
        # No explicit range: auto-widen until we get at least 10 jokes
        query, time_range = choose_best_time_range(base_query, min_results=10)

    jokes, has_more = fetch_feed_jokes(query, sort, show)
    vote_map = feed_vote_map(jokes)
    vote_tallies = feed_vote_tallies(jokes)
    settings = SiteSettings.get()

    return render_feed(
        "index.html",
        sort=sort,
        jokes=jokes,
        time_range=time_range,
        mode="jokes",
        settings=settings,
        vote_map=vote_map,
        vote_tallies=vote_tallies,
        page_views=page_views,
        show=show,
        has_more=has_more,
        page_size=FEED_PAGE_SIZE,
        category_name=category_name,
        subcategory_name=subcategory_name,
        canonical_url=url_for("main.index", _external=True),
        noindex=bool(request.args),
    )


@main_bp.route("/memes")
def memes():
    # Query params (with session-cookie fallback to avoid client double-load)
    requested_range = resolve_feed_range()
    category_name = request.args.get("category", None)
    subcategory_name = request.args.get("subcategory", None)
    sort = resolve_feed_sort()
    show = resolve_feed_show()

    # Base query: memes only
    base_query = approved_jokes_query().filter_by(is_meme=True)

    # Optional category filter
    if category_name:
        category = Category.query.filter_by(name=category_name).first()
        if category:
            base_query = base_query.filter_by(category_id=category.id)
    if subcategory_name:
        sub = Subcategory.query.filter_by(name=subcategory_name).first()
        if sub:
            base_query = base_query.filter_by(subcategory_id=sub.id)

    # Time range logic (same as before)
    valid_ranges = {"today", "week", "month", "all"}
    if requested_range in valid_ranges:
        time_range = requested_range
        query = apply_time_filter(base_query, time_range)
    else:
        query, time_range = choose_best_time_range(base_query, min_results=10)

    jokes, has_more = fetch_feed_jokes(query, sort, show)
    vote_map = feed_vote_map(jokes)
    vote_tallies = feed_vote_tallies(jokes)
    settings = SiteSettings.get()

    return render_feed(
        "index.html",
        sort=sort,
        jokes=jokes,
        mode="memes",
        time_range=time_range,
        settings=settings,
        vote_map=vote_map,
        vote_tallies=vote_tallies,
        page_views=None,
        show=show,
        has_more=has_more,
        page_size=FEED_PAGE_SIZE,
        category_name=category_name,
        subcategory_name=subcategory_name,
    )


@main_bp.route("/clips")
def clips():
    requested_range = resolve_feed_range()
    category_name = request.args.get("category", None)
    subcategory_name = request.args.get("subcategory", None)
    sort = resolve_feed_sort()
    show = resolve_feed_show()

    base_query = approved_jokes_query().filter_by(is_clip=True)

    if category_name:
        category = Category.query.filter_by(name=category_name).first()
        if category:
            base_query = base_query.filter_by(category_id=category.id)
    if subcategory_name:
        sub = Subcategory.query.filter_by(name=subcategory_name).first()
        if sub:
            base_query = base_query.filter_by(subcategory_id=sub.id)

    valid_ranges = {"today", "week", "month", "all"}
    # Clips are sparse: may widen the *query* today→week→month when <3 items.
    # Artificial only — sticky/URL range (sessionStorage feed_range) and the
    # dropdown stay on the user's preferred setting so Jokes/Memes are unchanged.
    clips_effective_range = None
    if requested_range in valid_ranges:
        preferred_range = requested_range
        query, effective_range = expand_time_range_if_sparse(
            base_query, preferred_range, min_results=3
        )
        time_range = preferred_range  # UI / mode links / sticky
        if effective_range != preferred_range:
            clips_effective_range = effective_range
    else:
        # No range in URL yet: pick a window with enough clips for this view only
        query, effective_range = choose_best_time_range(base_query, min_results=3)
        time_range = effective_range
        preferred_range = effective_range

    jokes, has_more = fetch_feed_jokes(query, sort, show)
    vote_map = feed_vote_map(jokes)
    vote_tallies = feed_vote_tallies(jokes)
    settings = SiteSettings.get()

    return render_feed(
        "index.html",
        sort=sort,
        jokes=jokes,
        mode="clips",
        time_range=time_range,
        clips_effective_range=clips_effective_range,
        settings=settings,
        vote_map=vote_map,
        vote_tallies=vote_tallies,
        page_views=None,
        show=show,
        has_more=has_more,
        page_size=FEED_PAGE_SIZE,
        category_name=category_name,
        subcategory_name=subcategory_name,
    )


@main_bp.route("/search")
def search():
    """Search jokes/memes by time range, date range, category/categories, score, username and keyword."""

    # Inputs
    time_range = resolve_feed_range() or "today"

    search_type = request.args.get("type", "all")  # all|jokes|memes
    # NEW: multi-category selection (comma-separated ids)
    category_ids_raw = (request.args.get("category_ids") or "").strip()
    category_id_raw = (request.args.get("category_id") or "").strip()  # legacy
    subcategory_ids_raw = (request.args.get("subcategory_ids") or "").strip()
    username = (request.args.get("username") or "").strip()
    min_score_raw = (request.args.get("min_score") or "").strip()
    date_from_raw = (request.args.get("date_from") or "").strip()
    date_to_raw = (request.args.get("date_to") or "").strip()

    # NEW: keyword / phrase search (body/title)
    q_raw = (request.args.get("q") or "").strip()

    # NEW: sort
    sort = (request.args.get("sort") or "newest").strip()
    valid_sorts = {"newest", "oldest", "score_desc", "score_asc", "comments_desc"}
    if sort not in valid_sorts:
        sort = "newest"

    # Base query
    query = approved_jokes_query()

    if search_type == "jokes":
        query = query.filter_by(is_meme=False, is_clip=False)
    elif search_type == "memes":
        query = query.filter_by(is_meme=True)

    # Categories (multi)
    selected_category_ids = []
    if category_ids_raw:
        for part in category_ids_raw.split(","):
            part = part.strip()
            if part.isdigit():
                selected_category_ids.append(int(part))
    elif category_id_raw and category_id_raw.isdigit():
        selected_category_ids = [int(category_id_raw)]

    if selected_category_ids:
        query = query.filter(Joke.category_id.in_(selected_category_ids))

    selected_subcategory_ids = []
    if subcategory_ids_raw:
        for part in subcategory_ids_raw.split(","):
            part = part.strip()
            if part.isdigit():
                selected_subcategory_ids.append(int(part))
    if selected_subcategory_ids:
        query = query.filter(Joke.subcategory_id.in_(selected_subcategory_ids))

    # Username filter (textbox, no dropdown = fewer spite campaigns)
    if username:
        query = query.join(User, Joke.user_id == User.id).filter(
            User.username.ilike(username)
        )

    # Keyword filter (simple LIKE on title/body)
    if q_raw:
        like = f"%{q_raw}%"
        query = query.filter(or_(Joke.body.ilike(like), Joke.title.ilike(like)))

    # Score/rating filter
    if min_score_raw:
        try:
            query = query.filter(Joke.score >= int(min_score_raw))
        except ValueError:
            pass

    # Date filtering: explicit date_from/date_to wins; otherwise use quick time-range filter.
    used_explicit_dates = False
    if date_from_raw or date_to_raw:
        try:
            if date_from_raw:
                dt_from = datetime.strptime(date_from_raw, "%Y-%m-%d")
                query = query.filter(Joke.created_at >= dt_from)
            if date_to_raw:
                dt_to = datetime.strptime(date_to_raw, "%Y-%m-%d") + timedelta(days=1)
                query = query.filter(Joke.created_at < dt_to)
            used_explicit_dates = True
        except ValueError:
            used_explicit_dates = False

    if not used_explicit_dates:
        query = apply_time_filter(query, time_range)

    # Sorting
    if sort == "oldest":
        query = query.order_by(Joke.created_at.asc())
    elif sort == "score_desc":
        query = query.order_by(Joke.score.desc(), Joke.created_at.desc())
    elif sort == "score_asc":
        query = query.order_by(Joke.score.asc(), Joke.created_at.desc())
    elif sort == "comments_desc":
        # comments count via subquery; stable tiebreaker: newest first
        cc = (
            db.session.query(
                Comment.joke_id.label("joke_id"),
                func.count(Comment.id).label("comment_count"),
            )
            .group_by(Comment.joke_id)
            .subquery()
        )
        query = query.outerjoin(cc, Joke.id == cc.c.joke_id).order_by(
            func.coalesce(cc.c.comment_count, 0).desc(),
            Joke.created_at.desc(),
        )
    else:
        # newest (default)
        query = query.order_by(Joke.created_at.desc())

    # Cap to keep it fast
    results = query.options(*feed_relationships()).limit(200).all()
    load_feed_comment_counts(results)

    # Vote glow mapping (same as index)
    vote_map = {}
    if current_user.is_authenticated and results:
        ids = [j.id for j in results]
        votes = Vote.query.filter(
            Vote.user_id == current_user.id,
            Vote.joke_id.in_(ids),
        ).all()
        vote_map = {v.joke_id: v.value for v in votes}
    vote_tallies = feed_vote_tallies(results)

    categories = Category.query.options(selectinload(Category.subcategories)).order_by(Category.name.asc()).all()
    subcategories_by_category = subcategories_by_category_map(categories)
    # Flat list of subcats relevant to selected categories (or all if none selected)
    searchable_subcategories = []
    if selected_category_ids:
        for cid in selected_category_ids:
            for s in subcategories_by_category.get(cid, []):
                searchable_subcategories.append(
                    {"id": s["id"], "name": s["name"], "category_id": cid}
                )
    else:
        for cid, subs in subcategories_by_category.items():
            for s in subs:
                searchable_subcategories.append(
                    {"id": s["id"], "name": s["name"], "category_id": cid}
                )
    searchable_subcategories.sort(key=lambda x: (x["name"] or "").lower())

    current_args = request.args.to_dict(flat=True)

    # Category URLs for the category badge inside result cards:
    # clicking a badge should set ONLY that category (replace current category selection)
    base_args = request.args.to_dict(flat=True)
    base_args.pop("category_id", None)
    base_args.pop("category_ids", None)
    base_args.pop("subcategory_ids", None)

    category_url_map = {}
    for cat in categories:
        args = dict(base_args)
        args["category_ids"] = str(cat.id)
        category_url_map[cat.id] = url_for("main.search", **args)

    subcategory_url_map = {}
    for row in searchable_subcategories:
        args = dict(base_args)
        # Pin parent category + this subcategory for a focused result set
        parent_id = row.get("category_id")
        if parent_id:
            args["category_ids"] = str(parent_id)
        args["subcategory_ids"] = str(row["id"])
        subcategory_url_map[row["id"]] = url_for("main.search", **args)

    return render_template(
        "search.html",
        results=results,
        categories=categories,
        category_url_map=category_url_map,
        subcategory_url_map=subcategory_url_map,
        subcategories_by_category=subcategories_by_category,
        searchable_subcategories=searchable_subcategories,
        time_range=time_range,
        vote_map=vote_map,
        vote_tallies=vote_tallies,
        current_args=current_args,
        search_type=search_type,
        selected_category_ids=selected_category_ids,
        selected_subcategory_ids=selected_subcategory_ids,
        q=q_raw,
        sort=sort,
        noindex=True,
        canonical_url=url_for("main.search", _external=True),
    )


@main_bp.route("/jokes/<int:joke_id>")
def joke_detail(joke_id):
    joke = Joke.query.get(joke_id)
    if not joke:
        from .politics import store as politics_store
        with politics_store() as connection:
            moved=connection.execute('SELECT post_id FROM transfers WHERE source_id=? ORDER BY moved_at DESC LIMIT 1',(joke_id,)).fetchone()
        if moved:
            return redirect(url_for('politics.detail',post_id=moved[0]))
        # Check if joke was archived (e.g. duplicate merge or soft-deleted)
        archived = ArchivedJoke.query.filter_by(original_joke_id=joke_id).first()
        if archived and archived.related_kept_joke_id:
            # Resolve duplicate merge chain to active kept joke
            target_id = archived.related_kept_joke_id
            visited = {joke_id}
            while target_id and target_id not in visited:
                visited.add(target_id)
                target_joke = Joke.query.get(target_id)
                if (
                    target_joke
                    and target_joke.review_status == "approved"
                    and not target_joke.is_quarantined
                    and (current_user.is_authenticated or not target_joke.joke_auth_users_only)
                ):
                    return redirect(
                        url_for("main.joke_detail", joke_id=target_joke.id),
                        code=301,
                    )
                next_archived = ArchivedJoke.query.filter_by(
                    original_joke_id=target_id
                ).first()
                if next_archived and next_archived.related_kept_joke_id:
                    target_id = next_archived.related_kept_joke_id
                else:
                    break
        abort(410)

    from .quarantine import require_quarantine_access
    require_quarantine_access(joke)

    if joke.joke_auth_users_only and not current_user.is_authenticated:
        abort(404)

    if joke.review_status != "approved":
        if not current_user.is_authenticated or not (
            current_user.is_admin
            or current_user.is_moderator
            or current_user.id == joke.user_id
        ):
            if joke.review_status == "rejected":
                abort(410)
            abort(404)
    # A public URL may also show an auth-only, pending or quarantined post to
    # privileged viewers. Only approved, fully public detail HTML can be compressed.
    from flask import g
    g.compressible_public_joke = (
        joke.review_status == "approved" and not joke.is_quarantined
        and not joke.joke_auth_users_only
    )
    comments = (
        Comment.query.filter_by(joke_id=joke.id)
        .order_by(desc(Comment.created_at))
        .all()
    )
    user_vote = 0
    is_following = False
    if current_user.is_authenticated:
        v = Vote.query.filter_by(user_id=current_user.id, joke_id=joke.id).first()
        if v:
            user_vote = v.value  # +1, +2, or -1
        # Owner viewing their post clears "unseen comments" glow for this joke
        if current_user.id == joke.user_id:
            try:
                from .comment_reads import mark_joke_comments_seen

                mark_joke_comments_seen(current_user.id, joke.id)
            except Exception:
                current_app.logger.exception(
                    "mark_joke_comments_seen failed joke=%s", joke.id
                )
        try:
            from .follows import is_following as _is_following
            from .follows import mark_followed_joke_seen

            is_following = _is_following(current_user.id, joke.id)
            if is_following:
                mark_followed_joke_seen(current_user.id, joke.id)
        except Exception:
            current_app.logger.exception(
                "follow seen/check failed joke=%s", joke.id
            )
    vote_tallies = {joke.id: joke_vote_tallies(joke.id)}
    # Reactions for comments on this joke
    comment_ids = [c.id for c in comments]
    reaction_summary = {}
    user_reactions = {}

    if comment_ids:
        # overall counts per comment per reaction type
        rows = (
            db.session.query(
                JokeCommentReaction.comment_id,
                JokeCommentReaction.reaction_type,
                func.count(JokeCommentReaction.id),
            )
            .filter(JokeCommentReaction.comment_id.in_(comment_ids))
            .group_by(JokeCommentReaction.comment_id, JokeCommentReaction.reaction_type)
            .all()
        )
        for comment_id, reaction_type, count in rows:
            reaction_summary.setdefault(comment_id, {})[reaction_type] = count
        if current_user.is_authenticated:
            rows = (
                JokeCommentReaction.query.filter_by(user_id=current_user.id)
                .filter(JokeCommentReaction.comment_id.in_(comment_ids))
                .all()
            )
            for jr in rows:
                user_reactions[jr.comment_id] = jr.reaction_type
    # Per-joke SEO (unique title/description; OG points at this URL)
    canon = url_for("main.joke_detail", joke_id=joke.id, _external=True)
    body_snip = seo_text_snippet(joke.body or "", 160)
    if joke.is_meme and not body_snip:
        body_snip = "Meme on BannedFromHeaven.com – sickipedia style dark humour."
    elif joke.is_clip and not body_snip:
        body_snip = "Video clip on BannedFromHeaven.com – sickipedia style dark humour."
    elif not body_snip:
        body_snip = (
            "Sickipedia style joke on BannedFromHeaven.com – dark humour and "
            "offensive comedy."
        )
    title_snip = seo_text_snippet(joke.body or joke.title or "Joke", 70) or "Joke"
    page_title = f"{title_snip} – BannedFromHeaven.com"
    # Prefer meme image for social cards when present
    og_image = None
    if joke.is_meme and joke.image_filename:
        try:
            from flask import current_app

            base = (current_app.config.get("UPLOADS_URL") or "").rstrip("/")
            if base:
                og_image = f"{base}/{joke.image_filename}"
        except Exception:
            og_image = None

    return render_template(
        "joke_detail.html",
        joke=joke,
        comments=comments,
        user_vote=user_vote,
        is_following=is_following,
        vote_tallies=vote_tallies,
        reaction_types=REACTION_TYPES,
        reaction_summary=reaction_summary,
        user_reactions=user_reactions,
        canonical_url=canon,
        noindex=False,
        meta_description=body_snip,
        og_url=canon,
        og_type="article",
        og_title=page_title,
        og_description=body_snip,
        **({"og_image": og_image} if og_image else {}),
        page_title=page_title,
    )


PROFILE_SORT_COOKIE = "profile_sort"
PROFILE_SORT_MAX_AGE = 60 * 60 * 24 * 365  # 1 year
VALID_PROFILE_SORTS = frozenset({"highest", "newest"})


def resolve_profile_sort() -> str:
    """Prefer ?sort=…, else profile_sort cookie, default highest (score)."""
    sort = (request.args.get("sort") or "").strip().lower()
    if sort not in VALID_PROFILE_SORTS:
        sort = (request.cookies.get(PROFILE_SORT_COOKIE) or "").strip().lower()
    # Accept "best" as alias in case users reuse the feed cookie value by habit
    if sort == "best":
        sort = "highest"
    if sort not in VALID_PROFILE_SORTS:
        sort = "highest"
    return sort


@main_bp.route("/user/<username>")
def user_profile(username):
    if not username or username.lower() in ("none", "null", "undefined"):
        return redirect(url_for("main.index"), code=301)
    user = User.query.filter_by(username=username).first_or_404()
    sort = resolve_profile_sort()

    # All public post types (jokes, memes, clips) — was wrongly is_meme=False only
    query = approved_jokes_query().filter_by(user_id=user.id)
    if sort == "newest":
        query = query.order_by(Joke.created_at.desc(), Joke.id.desc())
    else:
        query = query.order_by(Joke.score.desc(), Joke.created_at.desc())
    jokes = query.all()

    public_comment_count = Comment.query.filter(
        Comment.user_id == user.id,
        Comment.joke_id.in_(approved_jokes_query().with_entities(Joke.id)),
    ).count()

    from .user_display import ban_remaining_label
    own_ban_remaining = ban_remaining_label(user.ban_until) if current_user.is_authenticated and current_user.id == user.id and user.is_banned() else None
    resp = make_response(
        render_template(
            "user_profile.html",
            own_ban_remaining=own_ban_remaining,
            profile_user=user,
            jokes=jokes,
            public_post_count=len(jokes),
            public_comment_count=public_comment_count,
            sort=sort,
        )
    )
    if current_user.is_authenticated and current_user.id == user.id:
        resp.headers["Cache-Control"] = "private, no-store"
    resp.set_cookie(
        PROFILE_SORT_COOKIE,
        sort,
        max_age=PROFILE_SORT_MAX_AGE,
        samesite="Lax",
        secure=True,
        httponly=False,
        path="/",
    )
    return resp


@main_bp.route("/account/profile", methods=["GET", "POST"])
@login_required
def edit_profile():
    from .models import UserProfile

    profile = current_user.profile
    if profile is None:
        profile = UserProfile(user=current_user)
        db.session.add(profile)
        db.session.commit()  # make sure it exists in DB and in the session

    if request.method == "POST":
        p = profile
        p.about_me = request.form.get("about_me", "").strip() or None
        p.location = request.form.get("location", "").strip() or None

        facebook_raw = request.form.get("facebook_url", "").strip()
        p.facebook_url = facebook_raw[:120] if facebook_raw else None

        age_raw = request.form.get("age", "").strip()
        p.age = int(age_raw) if age_raw.isdigit() else None

        # Hide checkboxes: present → checked
        p.hide_location = bool(request.form.get("hide_location"))
        p.hide_age = bool(request.form.get("hide_age"))
        p.hide_facebook = bool(request.form.get("hide_facebook"))

        file = request.files.get("profile_picture")
        if file and file.filename:
            try:
                from .media_validation import sanitize_profile_picture
                clean_bytes = sanitize_profile_picture(file)
            except ValueError as exc:
                flash(str(exc), "danger")
                return render_template("edit_profile.html", user=current_user), 400

            filename = f"{current_user.id}_pfp_{secrets.token_hex(8)}.jpg"
            upload_path = os.path.join(current_app.config["UPLOAD_FOLDER"], filename)
            with open(upload_path, "wb") as f_out:
                f_out.write(clean_bytes)
            p.profile_picture = filename

        db.session.commit()
        flash("Profile updated.", "success")
        return redirect(url_for("main.user_profile", username=current_user.username))

    return render_template("edit_profile.html", user=current_user)


@main_bp.route("/api/uploads/sign", methods=["POST"])
@login_required
def uploads_sign():
    if current_user.is_banned():
        return jsonify({"ok": False, "error": "Banned accounts cannot upload media."}), 403
    data = request.get_json(silent=True) or {}
    joke_type = (data.get("joke_type") or "").strip().lower()
    if joke_type not in ("meme", "clip"):
        return jsonify({"ok": False, "error": "Invalid joke_type"}), 400

    token = _uploads_serializer().dumps({"uid": current_user.id, "jt": joke_type})
    return jsonify({"ok": True, "token": token})


@main_bp.route("/api/uploads/verify-token", methods=["POST"])
def uploads_verify_token():
    """Internal endpoint called by upload_worker during tusd pre-create and post-finish."""
    _require_uploads_secret()

    data = request.get_json(silent=True) or {}
    token = (data.get("token") or "").strip()
    expected_jt = (data.get("joke_type") or "").strip().lower()
    allow_longer_age = bool(data.get("allow_longer_age"))

    if not token:
        return jsonify({"ok": False, "error": "Authentication required."}), 401
    if expected_jt not in ("meme", "clip"):
        return jsonify({"ok": False, "error": "Invalid upload type."}), 400

    max_age = 1800 if allow_longer_age else 900
    try:
        payload = _uploads_serializer().loads(token, max_age=max_age)
    except SignatureExpired:
        return jsonify({"ok": False, "error": "Upload token expired. Refresh and try again."}), 401
    except BadSignature:
        return jsonify({"ok": False, "error": "Invalid upload token."}), 401

    token_jt = (payload.get("jt") or "").strip().lower()
    if token_jt != expected_jt:
        return jsonify({"ok": False, "error": "Upload type does not match token."}), 403

    user_id = int(payload.get("uid") or 0)
    user = User.query.get(user_id)
    if not user:
        return jsonify({"ok": False, "error": "Account not found."}), 403
    if user.is_banned():
        return jsonify({"ok": False, "error": "Account is banned from uploading."}), 403

    from .banning import is_blacklisted
    if is_blacklisted("username", user.username) or is_blacklisted("email", user.email):
        return jsonify({"ok": False, "error": "Account is blocked from uploading."}), 403

    return jsonify(
        {
            "ok": True,
            "uid": user.id,
            "joke_type": token_jt,
            "max_clip_size_mb": get_max_clip_size_mb(),
        }
    )


@main_bp.route("/api/uploads/finalize", methods=["POST"])
def uploads_finalize():
    _require_uploads_secret()

    data = request.get_json(silent=True) or {}
    token = (data.get("token") or "").strip()
    if not token:
        return jsonify({"ok": False, "error": "Missing token"}), 400

    try:
        payload = _uploads_serializer().loads(token, max_age=1800)
    except SignatureExpired:
        return jsonify({"ok": False, "error": "Token expired"}), 401
    except BadSignature:
        return jsonify({"ok": False, "error": "Bad token"}), 401

    user_id = int(payload.get("uid") or 0)
    joke_type = (data.get("joke_type") or payload.get("jt") or "").strip().lower()
    if joke_type not in ("meme", "clip"):
        return jsonify({"ok": False, "error": "Invalid joke_type"}), 400

    user = User.query.get(user_id)
    if not user:
        return jsonify({"ok": False, "error": "User not found"}), 404
    if user.is_banned():
        return jsonify({"ok": False, "error": "Banned accounts cannot upload."}), 403

    category_id_int, subcategory_id_int = resolve_category_subcategory(
        data.get("category_id"), data.get("subcategory_id")
    )

    body = (data.get("body") or "").strip()
    body, body_format = prepare_joke_body(body, data.get("body_format"), user)
    salute_to = normalize_salute_to(
        data.get("salute_to"), actor_username=user.username
    )

    is_meme = joke_type == "meme"
    is_clip = joke_type == "clip"

    image_filename = (data.get("image_filename") or "").strip() or None
    video_filename = (data.get("video_filename") or "").strip() or None
    video_thumb = (data.get("video_thumb") or "").strip() or None
    video_duration = data.get("video_duration")
    video_size = data.get("video_size")

    if is_meme and not image_filename:
        return jsonify({"ok": False, "error": "Missing image_filename"}), 400
    if is_clip and not video_filename:
        return jsonify({"ok": False, "error": "Missing video_filename"}), 400

    as_draft = str(data.get("as_draft") or "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    draft_id_raw = data.get("draft_id")
    try:
        draft_id = int(draft_id_raw) if draft_id_raw not in (None, "") else None
    except (TypeError, ValueError):
        draft_id = None

    # --- Save / update draft (media already processed by upload worker) ---
    if as_draft:
        draft = None
        if draft_id:
            draft = get_user_draft(draft_id, user.id)
            if not draft:
                return jsonify({"ok": False, "error": "Draft not found"}), 404
        else:
            n = JokeDraft.query.filter_by(user_id=user.id).count()
            if n >= MAX_JOKE_DRAFTS_PER_USER:
                return (
                    jsonify(
                        {
                            "ok": False,
                            "error": (
                                f"Draft limit reached ({MAX_JOKE_DRAFTS_PER_USER}). "
                                "Delete or submit an existing draft."
                            ),
                        }
                    ),
                    400,
                )
            draft = JokeDraft(user_id=user.id, joke_type=joke_type, body="")
            db.session.add(draft)
            db.session.flush()

        set_draft_type(draft, joke_type)
        draft.body = body
        draft.body_format = body_format
        draft.salute_to = salute_to
        draft.category_id = category_id_int
        draft.subcategory_id = subcategory_id_int
        draft.updated_at = datetime.utcnow()
        apply_draft_media_replacement(
            draft,
            joke_type=joke_type,
            image_filename=image_filename,
            video_filename=video_filename,
            video_thumb=video_thumb,
            video_duration=video_duration,
            video_size=video_size,
        )
        db.session.commit()
        return jsonify({"ok": True, "draft_id": draft.id, "as_draft": True})

    if is_meme:
        title = "Meme"
    elif is_clip:
        title = body[:80] or "Clip"
    else:
        title = body[:80]

    settings = SiteSettings.get()

    if settings.max_jokes_per_hour and settings.max_jokes_per_hour > 0:
        hour_count = Joke.query.filter(
            Joke.user_id == user.id,
            Joke.created_at >= func.datetime("now", "-1 hour"),
        ).count()
        if hour_count >= settings.max_jokes_per_hour:
            return (
                jsonify(
                    {
                        "ok": False,
                        "error": f"Rate limit: {settings.max_jokes_per_hour}/hour",
                    }
                ),
                429,
            )

    if settings.max_jokes_per_day and settings.max_jokes_per_day > 0:
        day_count = Joke.query.filter(
            Joke.user_id == user.id,
            Joke.created_at >= func.datetime("now", "-1 day"),
        ).count()
        if day_count >= settings.max_jokes_per_day:
            return (
                jsonify(
                    {
                        "ok": False,
                        "error": f"Daily limit: {settings.max_jokes_per_day}/day",
                    }
                ),
                429,
            )

    joke = Joke(
        body=body,
        body_format=body_format,
        category_id=category_id_int,
        subcategory_id=subcategory_id_int,
        image_filename=image_filename,
        is_clip=is_clip,
        is_meme=is_meme,
        salute_to=salute_to,
        title=title,
        user_id=user.id,
        video_duration=video_duration,
        video_filename=video_filename,
        video_thumb=video_thumb,
        video_size=video_size,
    )
    joke.review_status = "pending" if user.needs_moderator else "approved"
    db.session.add(joke)
    db.session.flush()
    if joke.review_status == "approved":
        auto_vote = Vote(user_id=user.id, joke_id=joke.id, value=1)
        db.session.add(auto_vote)
        joke.score += 1
        user.reputation += 1

    # Publishing from a draft: drop draft row but keep the new media files.
    if draft_id:
        old_draft = get_user_draft(draft_id, user.id)
        if old_draft:
            # Only delete media that was not carried over into the new joke
            if (
                old_draft.image_filename
                and old_draft.image_filename != image_filename
            ):
                _safe_unlink_upload(old_draft.image_filename, "UPLOAD_FOLDER")
            if (
                old_draft.video_filename
                and old_draft.video_filename != video_filename
            ):
                _safe_unlink_upload(old_draft.video_filename, "CLIPS_FOLDER")
            if old_draft.video_thumb and old_draft.video_thumb != video_thumb:
                _safe_unlink_upload(old_draft.video_thumb, "CLIP_THUMBS_FOLDER")
            db.session.delete(old_draft)

    db.session.commit()
    return jsonify({"ok": True, "joke_id": joke.id, "review_status": joke.review_status})


def resolve_submit_joke_type() -> str:
    """
    Prefer form (POST) → explicit ?type= → 'joke'.
    No sticky cookie — media selection drives meme/clip on the submit form.
    """
    if request.method == "POST":
        jt = (request.form.get("joke_type") or "").strip().lower()
    else:
        jt = (
            request.args.get("type")
            or request.args.get("joke_type")
            or ""
        ).strip().lower()
    if jt not in VALID_SUBMIT_TYPES:
        jt = "joke"
    return jt


def render_submit_joke(categories, joke_type: str, **extra):
    """Render submit form (defaults to plain joke; clears legacy sticky type cookie)."""
    if "drafts" not in extra and current_user.is_authenticated:
        extra["drafts"] = list_user_drafts(current_user.id)
    if "draft" not in extra:
        extra["draft"] = None
    if "subcategories_by_category" not in extra:
        extra["subcategories_by_category"] = subcategories_by_category_map(categories)
    if current_user.is_authenticated:
        extra.setdefault("staff_html_ok", user_can_post_html(current_user))
    resp = make_response(
        render_template(
            "submit_joke.html",
            categories=categories,
            joke_type=joke_type,
            **extra,
        )
    )
    # Expire legacy sticky type cookie so it cannot override defaults
    resp.set_cookie(
        SUBMIT_TYPE_COOKIE,
        "",
        max_age=0,
        samesite="Lax",
        secure=True,
        httponly=False,
        path="/",
    )
    return resp


def _submit_clip_template_vars():
    return {
        "max_clip_size_mb": get_max_clip_size_mb(),
        "max_clip_length_seconds": get_max_clip_length_seconds(),
        "max_clip_length_human": human_clip_length(get_max_clip_length_seconds()),
    }


def _parse_category_id(raw):
    try:
        return int(raw) if raw not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _parse_subcategory_id(raw):
    try:
        return int(raw) if raw not in (None, "") else None
    except (TypeError, ValueError):
        return None


def resolve_category_subcategory(category_raw, subcategory_raw):
    """
    Parse category_id + subcategory_id and ensure the sub belongs to the category.
    Returns (category_id|None, subcategory_id|None).
    """
    cat_id = _parse_category_id(category_raw)
    sub_id = _parse_subcategory_id(subcategory_raw)
    if not cat_id:
        return None, None
    if not Category.query.get(cat_id):
        return None, None
    if not sub_id:
        return cat_id, None
    sub = Subcategory.query.get(sub_id)
    if not sub or int(sub.category_id) != int(cat_id):
        return cat_id, None
    return cat_id, sub.id


def subcategories_by_category_map(categories=None):
    """{category_id: [{id, name}, ...]} for dependent selects / search pills."""
    if categories is None:
        categories = Category.query.order_by(Category.name.asc()).all()
    out = {}
    for c in categories:
        subs = sorted(
            list(c.subcategories or []),
            key=lambda s: ((s.sort_order or 0), (s.name or "").lower()),
        )
        out[c.id] = [{"id": s.id, "name": s.name} for s in subs]
    return out


def _save_joke_draft_from_form(
    *,
    joke_type: str,
    body: str,
    salute_to,
    category_id,
    draft: JokeDraft | None,
    subcategory_id=None,
    clear_media: bool = False,
    new_image_filename: str | None = None,
    new_video_tuple=None,
) -> JokeDraft:
    """Create or update a draft from the submit form (no rate limit)."""
    if draft is None:
        n = JokeDraft.query.filter_by(user_id=current_user.id).count()
        if n >= MAX_JOKE_DRAFTS_PER_USER:
            raise ValueError(
                f"Draft limit reached ({MAX_JOKE_DRAFTS_PER_USER}). "
                "Delete or submit an existing draft first."
            )
        draft = JokeDraft(user_id=current_user.id, joke_type=joke_type, body="")
        db.session.add(draft)
        db.session.flush()
    else:
        set_draft_type(draft, joke_type)

    draft.joke_type = joke_type if joke_type in VALID_SUBMIT_TYPES else "joke"
    draft.body = body or ""
    _, draft.body_format = prepare_joke_body(body, request.form.get("body_format"), current_user)
    draft.salute_to = salute_to
    draft.category_id = category_id
    draft.subcategory_id = subcategory_id
    draft.updated_at = datetime.utcnow()

    if clear_media:
        if draft.image_filename:
            _safe_unlink_upload(draft.image_filename, "UPLOAD_FOLDER")
            draft.image_filename = None
        if draft.video_filename:
            _safe_unlink_upload(draft.video_filename, "CLIPS_FOLDER")
            draft.video_filename = None
        if draft.video_thumb:
            _safe_unlink_upload(draft.video_thumb, "CLIP_THUMBS_FOLDER")
            draft.video_thumb = None
            draft.video_duration = None
            draft.video_size = None

    if new_image_filename:
        apply_draft_media_replacement(
            draft, joke_type="meme", image_filename=new_image_filename
        )
    if new_video_tuple:
        vf, vt, vd, vs = new_video_tuple
        apply_draft_media_replacement(
            draft,
            joke_type="clip",
            video_filename=vf,
            video_thumb=vt,
            video_duration=vd,
            video_size=vs,
        )

    # Minimal content check — allow incomplete drafts but not totally empty
    has_media = bool(draft.image_filename or draft.video_filename)
    if not (draft.body or "").strip() and not has_media:
        raise ValueError("Draft needs some text or media.")

    db.session.commit()
    return draft


@main_bp.route("/submit", methods=["GET", "POST"])
@login_required
def submit_joke():
    categories = Category.query.order_by(Category.name).all()
    clip_template_vars = _submit_clip_template_vars()

    # Load draft for edit (GET) or continuing a POST
    draft_id = request.values.get("draft_id", type=int) or request.args.get(
        "draft", type=int
    )
    draft = get_user_draft(draft_id, current_user.id) if draft_id else None
    if draft_id and not draft and request.method == "GET":
        flash("Draft not found.", "warning")
        return redirect(url_for("main.submit_joke"))

    if request.method == "GET":
        if draft:
            joke_type = (
                draft.joke_type
                if draft.joke_type in VALID_SUBMIT_TYPES
                else "joke"
            )
        else:
            joke_type = resolve_submit_joke_type()
        return render_submit_joke(
            categories, joke_type, draft=draft, **clip_template_vars
        )

    # --- POST ---
    form_action = (request.form.get("form_action") or "submit").strip().lower()
    joke_type = resolve_submit_joke_type()
    category_id, subcategory_id = resolve_category_subcategory(
        request.form.get("category_id"),
        request.form.get("subcategory_id"),
    )
    body = request.form.get("body", "").strip()
    salute_to = normalize_salute_to(
        request.form.get("salute_to", ""),
        actor_username=current_user.username,
    )
    body, body_format = prepare_joke_body(body, request.form.get("body_format"), current_user)

    # Re-bind draft from form (authoritative on POST)
    form_draft_id = request.form.get("draft_id", type=int)
    if form_draft_id:
        draft = get_user_draft(form_draft_id, current_user.id)
        if not draft:
            flash("Draft not found or already submitted.", "warning")
            return redirect(url_for("main.submit_joke"))
    else:
        draft = None

    is_meme = joke_type == "meme"
    is_clip = joke_type == "clip"
    clear_media = (request.form.get("clear_media") or "").strip() in (
        "1",
        "true",
        "yes",
        "on",
    )

    # ---------- Save draft ----------
    if form_action == "save_draft":
        new_image = None
        new_video = None
        # Optional multipart media on draft save (usually memes/clips use tus;
        # multipart still works for smaller files / no-JS).
        if is_meme and not clear_media:
            file = request.files.get("image")
            if file and file.filename:
                try:
                    new_image = process_meme_image(file)
                except ValueError as e:
                    flash(str(e), "danger")
                    return render_submit_joke(
                        categories,
                        joke_type,
                        draft=draft,
                        **clip_template_vars,
                    )
        elif is_clip and not clear_media:
            file = request.files.get("clip")
            if file and file.filename:
                try:
                    new_video = process_clip_video(file)
                except ValueError as e:
                    flash(str(e), "danger")
                    return render_submit_joke(
                        categories,
                        joke_type,
                        draft=draft,
                        **clip_template_vars,
                    )
        try:
            draft = _save_joke_draft_from_form(
                joke_type=joke_type,
                body=body,
                salute_to=salute_to,
                category_id=category_id,
                subcategory_id=subcategory_id,
                draft=draft,
                clear_media=clear_media,
                new_image_filename=new_image,
                new_video_tuple=new_video,
            )
        except ValueError as e:
            flash(str(e), "danger")
            return render_submit_joke(
                categories, joke_type, draft=draft, **clip_template_vars
            )
        flash("Draft saved.", "success")
        return redirect(url_for("main.submit_joke", draft=draft.id))

    # ---------- Publish ----------
    image_filename = None
    video_filename = None
    video_thumb = None
    video_duration = None
    video_size = None

    if is_meme:
        file = request.files.get("image")
        if file and file.filename:
            try:
                image_filename = process_meme_image(file)
            except ValueError as e:
                flash(str(e), "danger")
                return render_submit_joke(
                    categories, joke_type, draft=draft, **clip_template_vars
                )
        elif request.form.get("image_filename") and not clear_media:
            image_filename = (request.form.get("image_filename") or "").strip()
        elif draft and draft.image_filename and not clear_media:
            image_filename = draft.image_filename
        else:
            flash("Please upload a meme image (or open a draft that has one).", "danger")
            return render_submit_joke(
                categories, joke_type, draft=draft, **clip_template_vars
            )

        confirm_original = (request.form.get("confirm_original") or "").strip() in (
            "1",
            "true",
            "yes",
            "on",
        )
        if not confirm_original and image_filename:
            try:
                from .similarity import find_similar_memes
                from .duplicate_suggestions import sign_suggestions

                def _load_by_ids(ids):
                    return approved_jokes_query().filter(Joke.id.in_(list(ids))).all()

                similar = find_similar_memes(
                    image_filename=image_filename,
                    limit=6,
                    min_score=0.85,
                    load_jokes_by_ids=_load_by_ids,
                )
                if similar:
                    return render_template(
                        "submit_similar.html",
                        similar=similar,
                        draft_body=body,
                        draft_body_format=body_format,
                        draft_joke_type="meme",
                        draft_image_filename=image_filename,
                        draft_category_id=category_id or "",
                        draft_subcategory_id=subcategory_id or "",
                        draft_salute_to=salute_to or "",
                        draft_id=draft.id if draft else "",
                        hard_block=False,
                        suggestion_token=sign_suggestions(similar, actor_id=current_user.id,
                            body=body, image_filename=image_filename),
                    )
            except Exception:
                current_app.logger.exception("similar-meme check failed; posting anyway")

    elif is_clip:
        file = request.files.get("clip")
        if file and file.filename:
            try:
                video_filename, video_thumb, video_duration, video_size = (
                    process_clip_video(file)
                )
            except ValueError as e:
                flash(str(e), "danger")
                return render_submit_joke(
                    categories, joke_type, draft=draft, **clip_template_vars
                )
        elif draft and draft.video_filename and not clear_media:
            video_filename = draft.video_filename
            video_thumb = draft.video_thumb
            video_duration = draft.video_duration
            video_size = draft.video_size
        else:
            flash("Please upload a clip (or open a draft that has one).", "danger")
            return render_submit_joke(
                categories, joke_type, draft=draft, **clip_template_vars
            )

    else:
        if not body:
            flash("Joke text is required.", "danger")
            return render_submit_joke(
                categories, joke_type, draft=draft, **clip_template_vars
            )

        # Intermediate page: suggest possible copies before first publish.
        confirm_original = (request.form.get("confirm_original") or "").strip() in (
            "1",
            "true",
            "yes",
            "on",
        )
        try:
            from .similarity import hard_block_recent_duplicate

            hard = hard_block_recent_duplicate(
                body, actor_user_id=current_user.id
            )
        except Exception:
            current_app.logger.exception("hard_block_recent_duplicate failed")
            hard = None
        if hard:
            joke_hit, score, method = hard
            own = int(joke_hit.user_id) == int(current_user.id)
            return render_template(
                "submit_similar.html",
                similar=[(joke_hit, score, method)],
                draft_body=body,
                draft_body_format=body_format,
                draft_category_id=category_id or "",
                draft_salute_to=salute_to or "",
                draft_id=draft.id if draft else "",
                hard_block=True,
                hard_block_own=own,
            )

        if not confirm_original:
            try:
                from .similarity import find_similar_jokes, find_recent_quick_dupes
                from .duplicate_suggestions import sign_suggestions

                fuzzy_pool = (
                    approved_jokes_query()
                    .filter_by(is_meme=False, is_clip=False)
                    .order_by(Joke.id.desc())
                    .limit(800)
                    .all()
                )

                def _load_by_ids(ids):
                    return (
                        approved_jokes_query()
                        .filter(Joke.id.in_(list(ids)))
                        .all()
                    )

                similar = find_similar_jokes(
                    body,
                    jokes_for_fuzzy=fuzzy_pool,
                    joke_by_id={j.id: j for j in fuzzy_pool},
                    load_jokes_by_ids=_load_by_ids,
                    limit=8,
                    fuzzy_min=0.72,
                    embed_min=0.72,
                )
                for j, sc, meth in find_recent_quick_dupes(
                    body,
                    actor_user_id=current_user.id,
                    hours=48,
                    same_user_min=0.85,
                    site_exact_only=False,
                    site_min=0.92,
                ):
                    if not any(s[0].id == j.id for s in similar):
                        similar.append((j, sc, meth))
                similar.sort(key=lambda t: t[1], reverse=True)
                similar = similar[:8]
                if similar:
                    return render_template(
                        "submit_similar.html",
                        similar=similar,
                        suggestion_token=sign_suggestions(similar, actor_id=current_user.id, body=body),
                        draft_subcategory_id=subcategory_id or "",
                        draft_body=body,
                        draft_body_format=body_format,
                        draft_category_id=category_id or "",
                        draft_salute_to=salute_to or "",
                        draft_id=draft.id if draft else "",
                        hard_block=False,
                    )
            except Exception:
                current_app.logger.exception(
                    "similar-joke check failed; posting anyway"
                )

    if is_meme:
        title = "Meme"
    elif is_clip:
        title = body[:80] or "Clip"
    else:
        title = body[:80]
    settings = SiteSettings.get()

    if settings.max_jokes_per_hour and settings.max_jokes_per_hour > 0:
        hour_count = Joke.query.filter(
            Joke.user_id == current_user.id,
            Joke.created_at >= func.datetime("now", "-1 hour"),
        ).count()

        if hour_count >= settings.max_jokes_per_hour:
            flash(
                f"Rate limit: {settings.max_jokes_per_hour}/hour. Try again later.",
                "danger",
            )
            return render_submit_joke(
                categories, joke_type, draft=draft, **clip_template_vars
            )

    if settings.max_jokes_per_day and settings.max_jokes_per_day > 0:
        day_count = Joke.query.filter(
            Joke.user_id == current_user.id,
            Joke.created_at >= func.datetime("now", "-1 day"),
        ).count()

        if day_count >= settings.max_jokes_per_day:
            flash(
                f"Daily limit: {settings.max_jokes_per_day}/day. Try again later.",
                "danger",
            )
            return render_submit_joke(
                categories, joke_type, draft=draft, **clip_template_vars
            )

    joke = Joke(
        body=body,
        body_format=body_format,
        category_id=category_id,
        subcategory_id=subcategory_id,
        image_filename=image_filename,
        is_clip=is_clip,
        is_meme=is_meme,
        salute_to=salute_to,
        title=title,
        user_id=current_user.id,
        video_duration=video_duration,
        video_filename=video_filename,
        video_size=video_size,
        video_thumb=video_thumb,
    )

    if not is_meme and not is_clip and body:
        try:
            from .similarity import hard_block_recent_duplicate

            hard2 = hard_block_recent_duplicate(
                body, actor_user_id=current_user.id
            )
        except Exception:
            hard2 = None
        if hard2:
            joke_hit, score, method = hard2
            own = int(joke_hit.user_id) == int(current_user.id)
            return render_template(
                "submit_similar.html",
                similar=[(joke_hit, score, method)],
                draft_body=body,
                draft_body_format=body_format,
                draft_category_id=category_id or "",
                draft_salute_to=salute_to or "",
                draft_id=draft.id if draft else "",
                hard_block=True,
                hard_block_own=own,
            )

    joke.review_status = "pending" if current_user.needs_moderator else "approved"
    db.session.add(joke)
    db.session.flush()

    from .duplicates import flag_local_text_duplicates
    flag_local_text_duplicates(joke)

    # Signed evidence retains every displayed suggestion, even if X4 is now offline.
    from .duplicate_suggestions import queue_ignored_suggestions
    try:
        queue_ignored_suggestions(joke, request.form.get("suggestion_token"))
    except ValueError:
        db.session.rollback()
        abort(400, description="This duplicate check expired or changed. Return to Submit and check again.")

    if joke.review_status == "approved":
        auto_vote = Vote(user_id=current_user.id, joke_id=joke.id, value=1)
        db.session.add(auto_vote)
        joke.score += 1
        current_user.reputation += 1
        flash("Joke submitted.", "success")
        redirect_target = url_for("main.joke_detail", joke_id=joke.id)
    else:
        flash("Submission received. It will appear after moderator approval.", "info")
        redirect_target = url_for("main.index")

    # Remove draft after successful publish; keep media that is now on the joke
    if draft is not None:
        if draft.image_filename and draft.image_filename != image_filename:
            _safe_unlink_upload(draft.image_filename, "UPLOAD_FOLDER")
        if draft.video_filename and draft.video_filename != video_filename:
            _safe_unlink_upload(draft.video_filename, "CLIPS_FOLDER")
        if draft.video_thumb and draft.video_thumb != video_thumb:
            _safe_unlink_upload(draft.video_thumb, "CLIP_THUMBS_FOLDER")
        db.session.delete(draft)

    db.session.commit()

    try:
        from .embed_outbox import enqueue_joke_upsert

        enqueue_joke_upsert(
            joke_id=joke.id,
            body=joke.body or "",
            is_meme=bool(joke.is_meme),
            is_clip=bool(joke.is_clip),
        )
    except Exception:
        current_app.logger.exception(
            "embed outbox enqueue failed for joke %s", joke.id
        )

    resp = redirect(redirect_target)
    resp.set_cookie(
        SUBMIT_TYPE_COOKIE,
        "",
        max_age=0,
        samesite="Lax",
        secure=True,
        httponly=False,
        path="/",
    )
    return resp


@main_bp.route("/submit/drafts/<int:draft_id>/delete", methods=["POST"])
@login_required
def delete_joke_draft(draft_id):
    draft = get_user_draft(draft_id, current_user.id)
    if not draft:
        flash("Draft not found.", "warning")
        return redirect(url_for("main.submit_joke"))
    discard_joke_draft(draft, delete_media=True)
    db.session.commit()
    flash("Draft deleted.", "success")
    return redirect(url_for("main.submit_joke"))

@main_bp.route("/jokes/<int:joke_id>/comment", methods=["POST"])
@login_required
def add_comment(joke_id):
    body = request.form.get("body", "").strip()
    body = maybe_sanitize_post_html(body, current_user)
    if not body:
        flash("Comment cannot be empty.", "danger")
        return redirect(url_for("main.joke_detail", joke_id=joke_id))

    quoted_comment_id = request.form.get("quoted_comment_id", type=int)
    quoted_comment = None
    if quoted_comment_id:
        quoted_comment = Comment.query.filter_by(id=quoted_comment_id, joke_id=joke_id).first()
    comment = Comment(body=body, user_id=current_user.id, joke_id=joke_id, quoted_comment_id=quoted_comment.id if quoted_comment else None)
    db.session.add(comment)
    db.session.commit()

    # Default: follow the post when commenting (checkbox on by default).
    # Unchecked checkbox is omitted from the form → no follow.
    want_follow = (request.form.get("follow") or "").strip() in ("1", "true", "yes", "on")
    if want_follow:
        try:
            from .follows import follow_joke

            follow_joke(current_user.id, joke_id)
        except Exception:
            current_app.logger.exception(
                "auto-follow after comment failed joke=%s", joke_id
            )

    return redirect(url_for("main.joke_detail", joke_id=joke_id))


@main_bp.route("/wankerboard")
@login_required
def wankerboard():
    from .public_cache import USER_COUNTS_TTL, get_or_compute, get_vote_leaderboards

    lb_range = request.args.get("range", "24h")  # '24h', 'week', 'all'
    rep_leaderboard, upvote_leaderboard, downvote_leaderboard = get_vote_leaderboards(
        lb_range
    )

    def _load_user_counts():
        from .models import LoginAudit

        now = datetime.utcnow()
        recent_login_users = db.session.query(LoginAudit.user_id).filter(
            LoginAudit.success.is_(True),
            LoginAudit.created_at >= now - timedelta(days=30),
            LoginAudit.created_at <= now,
        )
        return (
            User.query.count(),
            User.query.filter(User.id.in_(recent_login_users)).count(),
        )

    total_user_count, recent_login_user_count = get_or_compute(
        ("wankerboard_user_counts",), USER_COUNTS_TTL, _load_user_counts
    )

    return render_template(
        "wankerboard.html",  # you can rename the file later if you want
        lb_range=lb_range,
        total_user_count=total_user_count,
        recent_login_user_count=recent_login_user_count,
        rep_leaderboard=rep_leaderboard,
        upvote_leaderboard=upvote_leaderboard,
        downvote_leaderboard=downvote_leaderboard,
    )


# Double-upvote (+2 hold) from this UK wall-clock time onward.
# Joke.created_at is stored as naive UTC (datetime.utcnow); compare in UTC.
# 24/07/2026 18:20 Europe/London → converted to UTC (BST = UTC+1 in July → 17:20 UTC).
_UK = ZoneInfo("Europe/London")
DOUBLE_VOTE_FROM_UK = datetime(2026, 7, 24, 18, 20, tzinfo=_UK)
DOUBLE_VOTE_FROM = DOUBLE_VOTE_FROM_UK.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)


def joke_allows_double_vote(joke: Joke) -> bool:
    """True if this joke may receive a +2 hold-upvote (posted on/after cutoff, UK time)."""
    created = getattr(joke, "created_at", None)
    if created is None:
        return False
    # Site stores naive UTC timestamps
    if created.tzinfo is not None:
        created = created.astimezone(ZoneInfo("UTC")).replace(tzinfo=None)
    return created >= DOUBLE_VOTE_FROM


@main_bp.app_context_processor
def inject_vote_helpers():
    return {
        "joke_allows_double_vote": joke_allows_double_vote,
        "double_vote_from_uk_label": "24/07/2026 18:20 UK",
    }


def _joke_vote_sum(joke_id: int) -> int:
    total = (
        db.session.query(func.coalesce(func.sum(Vote.value), 0))
        .filter(Vote.joke_id == joke_id)
        .scalar()
    )
    return int(total or 0)


def _vote_json_response(joke: Joke):
    """Return authoritative score + current user's vote (recompute score from rows)."""
    score = _joke_vote_sum(joke.id)
    if joke.score != score:
        joke.score = score
        db.session.commit()
    current_vote = Vote.query.filter_by(
        user_id=current_user.id, joke_id=joke.id
    ).first()
    user_vote = current_vote.value if current_vote else 0
    tallies = joke_vote_tallies(joke.id)
    return jsonify({
        "score": score,
        "user_vote": user_vote,
        "double_vote": joke_allows_double_vote(joke),
        "tallies": tallies,
    })


@main_bp.route("/api/jokes/<int:joke_id>/voters", methods=["GET"])
@login_required
def joke_voters(joke_id):
    """
    Moderator/admin only: list who voted and how (lazy-loaded for the 🛂 card).
    Returns [{username, value}, ...] ordered super(+2), up(+1), down(-1), then name.
    """
    if not (
        current_user.is_admin or getattr(current_user, "is_moderator", False)
    ):
        return jsonify({"error": "Forbidden"}), 403

    Joke.query.get_or_404(joke_id)
    rows = (
        db.session.query(User.username, Vote.value)
        .join(Vote, Vote.user_id == User.id)
        .filter(Vote.joke_id == joke_id)
        .all()
    )

    def sort_key(row):
        username, value = row
        # +2 first, then +1, then -1; name as tiebreaker
        order = {2: 0, 1: 1, -1: 2}.get(value, 9)
        return (order, (username or "").lower())

    voters = [
        {"username": u, "value": int(v)}
        for u, v in sorted(rows, key=sort_key)
    ]
    return jsonify({"ok": True, "joke_id": joke_id, "voters": voters})


@main_bp.route("/api/jokes/<int:joke_id>/vote", methods=["POST"])
def vote(joke_id):
    """
    Vote on a joke.
    - up + strength 1 (tap) or 2 (hold 2s, only on jokes from DOUBLE_VOTE_FROM)
    - down is always -1 (never -2)
    - authors keep the automatic +1 on post, but cannot vote again later
    """
    if not current_user.is_authenticated:
        return jsonify({"error": "Session expired — please log in again."}), 401
    joke = Joke.query.get_or_404(joke_id)
    data = request.get_json(silent=True) or {}
    direction = data.get("direction")

    if direction not in ("up", "down"):
        return jsonify({"error": "Invalid vote"}), 400

    # Own jokes: auto +1 on submit only — no later up/down from the author
    if joke.user_id == current_user.id:
        return jsonify({"error": "You cannot vote on your own joke"}), 403

    if direction == "down" and current_user.is_banned():
        return jsonify({"error": "Banned users cannot downvote"}), 403

    # Users flagged for submission review (needs_moderator) cannot downvote
    if direction == "down" and current_user.needs_moderator:
        return jsonify({"error": "Accounts under review cannot downvote"}), 403

    # Resolve target value
    if direction == "down":
        value = -1  # downvotes are never stronger than -1
    else:
        try:
            strength = int(data.get("strength", 1))
        except (TypeError, ValueError):
            strength = 1
        if strength not in (1, 2):
            strength = 1
        # Grandfather older jokes: no +2 before DOUBLE_VOTE_FROM
        if strength == 2 and not joke_allows_double_vote(joke):
            strength = 1
        value = strength

    author = joke.author

    def apply_delta(delta: int) -> None:
        joke.score = (joke.score or 0) + delta
        if author is not None:
            author.reputation = (author.reputation or 0) + delta

    existing = Vote.query.filter_by(
        user_id=current_user.id, joke_id=joke.id
    ).first()

    try:
        if existing:
            old = existing.value
            if old == value:
                # same vote again → clear vote
                db.session.delete(existing)
                apply_delta(-old)
            else:
                # change strength or flip direction: net -old + value
                existing.value = value
                apply_delta(value - old)
        else:
            db.session.add(
                Vote(user_id=current_user.id, joke_id=joke.id, value=value)
            )
            apply_delta(value)
        db.session.commit()
    except (IntegrityError, StaleDataError):
        # Concurrent double-click / race: another request already changed the row
        db.session.rollback()
        joke = Joke.query.get_or_404(joke_id)
        return _vote_json_response(joke)
    except OperationalError:
        db.session.rollback()
        return jsonify({"error": "Server busy — please try again."}), 503

    return _vote_json_response(joke)


@main_bp.route("/forum")
def forum():
    threads = ForumThread.query.order_by(ForumThread.created_at.desc()).all()
    return render_template("forum.html", threads=threads)


@main_bp.route("/joke/comment/<int:comment_id>/react", methods=["POST"])
@login_required
def react_to_joke_comment(comment_id):
    data = request.get_json(silent=True) or {}
    reaction_type = data.get("reaction_type")

    if (
        reaction_type is not None
        and reaction_type != "none"
        and reaction_type not in REACTION_TYPES
    ):
        return jsonify({"error": "invalid_reaction"}), 400

    comment = Comment.query.get_or_404(comment_id)

    existing = JokeCommentReaction.query.filter_by(
        user_id=current_user.id,
        comment_id=comment.id,
    ).first()

    # Toggle behaviour:
    # - "none" or same reaction → delete
    # - different reaction → update
    if reaction_type == "none" or (
        existing and existing.reaction_type == reaction_type
    ):
        if existing:
            db.session.delete(existing)
            db.session.commit()
        user_reaction = None
    else:
        if not existing:
            existing = JokeCommentReaction(
                user_id=current_user.id,
                comment_id=comment.id,
                reaction_type=reaction_type,
            )
            db.session.add(existing)
        else:
            existing.reaction_type = reaction_type

        db.session.commit()
        user_reaction = existing.reaction_type

    # Recompute counts for this comment
    rows = (
        db.session.query(
            JokeCommentReaction.reaction_type,
            func.count(JokeCommentReaction.id),
        )
        .filter_by(comment_id=comment.id)
        .group_by(JokeCommentReaction.reaction_type)
        .all()
    )
    counts = {rtype: count for rtype, count in rows}

    return jsonify(
        {
            "comment_id": comment.id,
            "user_reaction": user_reaction,
            "counts": counts,
        }
    )


@main_bp.route("/joke/comment/<int:comment_id>/reaction-users/<reaction_type>")
@login_required
def joke_comment_reaction_users(comment_id, reaction_type):
    if reaction_type not in REACTION_TYPES:
        return jsonify({"error": "invalid_reaction"}), 400

    comment = Comment.query.get_or_404(comment_id)

    rows = (
        JokeCommentReaction.query.filter_by(
            comment_id=comment.id, reaction_type=reaction_type
        )
        .join(User)
        .with_entities(User.username)
        .order_by(User.username.asc())
        .all()
    )
    usernames = [r[0] for r in rows]

    return jsonify(
        {
            "comment_id": comment.id,
            "reaction_type": reaction_type,
            "usernames": usernames,
        }
    )


@main_bp.route("/forum/new", methods=["GET", "POST"])
@login_required
def new_thread():
    if request.method == "POST":
        title = request.form.get("title", "").strip()
        body = request.form.get("body", "").strip()
        body = maybe_sanitize_post_html(body, current_user)
        if not title or not body:
            flash("Title and body are required.", "danger")
            return render_template("forum_new.html")

        thread = ForumThread(
            title=title,
            body=body,
            user_id=current_user.id,
        )
        db.session.add(thread)
        db.session.commit()
        return redirect(url_for("main.thread_detail", thread_id=thread.id))

    return render_template("forum_new.html")


@main_bp.route("/forum/<int:thread_id>")
def thread_detail(thread_id):
    thread = ForumThread.query.get(thread_id)
    if not thread:
        abort(410)
    replies = (
        ForumReply.query.filter_by(thread_id=thread.id)
        .order_by(ForumReply.created_at.asc())
        .all()
    )

    from sqlalchemy import func
    from app.models import ForumReaction, REACTION_TYPES

    # replies = thread.replies.order_by(...).all()

    reply_ids = [r.id for r in replies]
    reaction_summary = {}
    user_reactions = {}

    if reply_ids:
        # counts per reply + per reaction_type
        rows = (
            db.session.query(
                ForumReaction.reply_id,
                ForumReaction.reaction_type,
                func.count(ForumReaction.id),
            )
            .filter(ForumReaction.reply_id.in_(reply_ids))
            .group_by(ForumReaction.reply_id, ForumReaction.reaction_type)
            .all()
        )
        for reply_id, reaction_type, count in rows:
            reaction_summary.setdefault(reply_id, {})[reaction_type] = count

        if current_user.is_authenticated:
            rows = (
                ForumReaction.query.filter_by(user_id=current_user.id)
                .filter(ForumReaction.reply_id.in_(reply_ids))
                .all()
            )
            for fr in rows:
                user_reactions[fr.reply_id] = fr.reaction_type

    return render_template(
        "forum_thread.html",
        thread=thread,
        replies=replies,
        reaction_types=REACTION_TYPES,
        reaction_summary=reaction_summary,
        user_reactions=user_reactions,
    )


@main_bp.route("/forum/<int:thread_id>/reply", methods=["POST"])
@login_required
def add_reply(thread_id):
    thread = ForumThread.query.get_or_404(thread_id)
    body = request.form.get("body", "").strip()
    body = maybe_sanitize_post_html(body, current_user)
    if not body:
        flash("Reply cannot be empty.", "danger")
        return redirect(url_for("main.thread_detail", thread_id=thread.id))

    reply = ForumReply(
        body=body,
        user_id=current_user.id,
        thread_id=thread.id,
    )
    db.session.add(reply)
    db.session.commit()
    return redirect(url_for("main.thread_detail", thread_id=thread.id))


def seo_text_snippet(raw: str, limit: int = 160) -> str:
    """Plain-text snippet for meta description / titles (strip tags, collapse space)."""
    import re

    text = (raw or "").replace("\r", " ").replace("\n", " ").replace("\u00a0", " ")
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return ""
    if len(text) <= limit:
        return text
    cut = text[: limit - 1].rsplit(" ", 1)[0]
    return (cut or text[: limit - 1]).rstrip(".,;:") + "…"


@main_bp.route("/sitemap.xml")
def sitemap():
    urls = []
    today = datetime.utcnow().date().isoformat()

    # Core landing pages (clean, indexable)
    for endpoint in (
        "main.index",
        "main.memes",
        "main.clips",
        "forum.index",
        "main.wankerboard",
    ):
        try:
            urls.append({"loc": url_for(endpoint, _external=True), "lastmod": today})
        except Exception:
            pass

    # Approved, non-quarantined, publicly visible joke detail pages only
    for joke_id, created_at in (
        Joke.query.with_entities(Joke.id, Joke.created_at)
        .filter(
            Joke.review_status == "approved",
            Joke.is_quarantined.is_(False),
            Joke.joke_auth_users_only.is_(False),
        )
        .order_by(Joke.id.asc())
        .all()
    ):
        urls.append(
            {
                "loc": url_for("main.joke_detail", joke_id=joke_id, _external=True),
                "lastmod": created_at.date().isoformat() if created_at else today,
            }
        )

    xml = render_template("sitemap.xml", urls=urls)
    return Response(xml, mimetype="application/xml")


@main_bp.route("/messages")
@login_required
def inbox():
    # Subquery: for each sender -> latest message *to you* that isn't deleted
    subq = (
        db.session.query(func.max(Message.id).label("last_id"))
        .filter(
            Message.recipient_id == current_user.id,
            Message.deleted_by_recipient.is_(False),
        )
        .group_by(Message.sender_id)
        .subquery()
    )

    # Get those latest messages as real Message objects
    messages = (
        Message.query.join(subq, Message.id == subq.c.last_id)
        .order_by(Message.created_at.desc())
        .all()
    )

    return render_template("messages_inbox.html", messages=messages)


@main_bp.route("/messages/sent")
@login_required
def sent_messages():
    messages = (
        Message.query.filter_by(sender_id=current_user.id, deleted_by_sender=False)
        .order_by(Message.created_at.desc())
        .all()
    )
    return render_template("messages_sent.html", messages=messages)


@main_bp.route("/static/msg/<filename>")
@login_required
def message_image(filename):
    attachment = MessageImage.query.filter_by(filename=filename).first_or_404()
    msg = attachment.message
    if not (
        (current_user.id == msg.sender_id and not msg.deleted_by_sender)
        or (current_user.id == msg.recipient_id and not msg.deleted_by_recipient)
    ):
        abort(404)
    response = send_from_directory(
        image_folder(), attachment.filename, mimetype="image/webp", max_age=0
    )
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@main_bp.route("/messages/<int:message_id>", methods=["GET", "POST"])
@login_required
def view_message(message_id):
    # Base message to identify the conversation
    msg = Message.query.get_or_404(message_id)

    # Only participants can see it
    if current_user.id not in (msg.sender_id, msg.recipient_id):
        abort(403)

    # Who is the other user?
    other_user = msg.sender if msg.sender_id != current_user.id else msg.recipient

    # Mark all messages from them to you as read
    unread_from_other = Message.query.filter(
        Message.sender_id == other_user.id,
        Message.recipient_id == current_user.id,
        Message.read_at.is_(None),
    ).all()
    for m in unread_from_other:
        m.read_at = datetime.utcnow()
    db.session.commit()

    # Handle reply
    if request.method == "POST":
        limit_message_upload()
        if MessageBlock.query.filter_by(
            blocker_id=other_user.id, blocked_id=current_user.id
        ).first():
            flash("This user is not accepting messages from you.", "danger")
            return redirect(url_for("main.view_message", message_id=message_id))
        body = (request.form.get("body") or "").strip()
        subject = (request.form.get("subject") or "").strip()

        # Reuse subject if blank
        if not subject:
            subject = msg.subject or None

        reply = Message(
            sender_id=current_user.id,
            recipient_id=other_user.id,
            subject=subject,
            body=body,
        )
        try:
            save_message(reply)
        except ValueError as exc:
            flash(str(exc), "danger")
            return redirect(url_for("main.view_message", message_id=message_id))

        # Jump into the thread using the new message id
        return redirect(url_for("main.view_message", message_id=reply.id))

    # Full thread between you and other_user, newest at top
    # Full thread between you and other_user, newest at top
    thread = (
        Message.query.filter(
            or_(
                and_(
                    Message.sender_id == current_user.id,
                    Message.recipient_id == other_user.id,
                    Message.deleted_by_sender.is_(False),
                ),
                and_(
                    Message.sender_id == other_user.id,
                    Message.recipient_id == current_user.id,
                    Message.deleted_by_recipient.is_(False),
                ),
            )
        )
        .order_by(Message.created_at.desc())  # newest first
        .all()
    )

    # Is this user currently blocked by you?
    existing_block = MessageBlock.query.filter_by(
        blocker_id=current_user.id,
        blocked_id=other_user.id,
    ).first()
    is_blocked = existing_block is not None

    return render_template(
        "message_view.html",
        thread=thread,
        other_user=other_user,
        is_blocked=is_blocked,
    )


@main_bp.route("/messages/bulk_delete", methods=["POST"])
@login_required
def bulk_delete_messages():
    ids = request.form.getlist("message_ids")
    if not ids:
        flash("No messages selected.", "warning")
        return redirect(url_for("main.inbox"))

    msgs = Message.query.filter(Message.id.in_(ids)).all()
    for m in msgs:
        if m.recipient_id == current_user.id:
            m.deleted_by_recipient = True
        if m.sender_id == current_user.id:
            m.deleted_by_sender = True

    db.session.commit()
    flash("Messages deleted.", "success")
    return redirect(request.referrer or url_for("main.inbox"))


@main_bp.route("/messages/<int:message_id>/delete", methods=["POST"])
@login_required
def delete_message(message_id):
    msg = Message.query.get_or_404(message_id)

    # Only participants can delete
    if current_user.id not in (msg.sender_id, msg.recipient_id):
        abort(403)

    changed = False
    if msg.sender_id == current_user.id and not msg.deleted_by_sender:
        msg.deleted_by_sender = True
        changed = True
    if msg.recipient_id == current_user.id and not msg.deleted_by_recipient:
        msg.deleted_by_recipient = True
        changed = True

    if changed:
        db.session.commit()

    flash("Message deleted.", "success")
    return redirect(request.referrer or url_for("main.inbox"))


@main_bp.route("/messages/thread/<int:user_id>/delete", methods=["POST"])
@login_required
def delete_thread(user_id):
    """
    Soft-delete the whole conversation *for the current user only*.
    The other person still sees their copy until they delete it.
    """
    # Messages you sent -> mark deleted_by_sender
    Message.query.filter(
        Message.sender_id == current_user.id,
        Message.recipient_id == user_id,
        Message.deleted_by_sender.is_(False),
    ).update({Message.deleted_by_sender: True}, synchronize_session=False)

    # Messages you received -> mark deleted_by_recipient
    Message.query.filter(
        Message.sender_id == user_id,
        Message.recipient_id == current_user.id,
        Message.deleted_by_recipient.is_(False),
    ).update({Message.deleted_by_recipient: True}, synchronize_session=False)

    db.session.commit()
    flash("Conversation deleted.", "success")
    return redirect(url_for("main.inbox"))


@main_bp.route("/user/<username>/message", methods=["GET", "POST"])
@login_required
def send_message(username):
    recipient = User.query.filter_by(username=username).first_or_404()

    if recipient.id == current_user.id:
        flash("You can't message yourself.", "warning")
        return redirect(url_for("main.user_profile", username=recipient.username))

    # Check if they have blocked you
    blocked = MessageBlock.query.filter_by(
        blocker_id=recipient.id,
        blocked_id=current_user.id,
    ).first()
    if blocked:
        flash("This user is not accepting messages from you.", "danger")
        return redirect(url_for("main.user_profile", username=recipient.username))

    if request.method == "POST":
        limit_message_upload()
        subject = request.form.get("subject", "").strip() or None
        body = request.form.get("body", "").strip()
        body = maybe_sanitize_post_html(body, current_user)
        msg = Message(
            sender_id=current_user.id,
            recipient_id=recipient.id,
            subject=subject,
            body=body,
        )
        try:
            save_message(msg)
        except ValueError as exc:
            flash(str(exc), "danger")
        else:
            flash("Message sent.", "success")
            return redirect(url_for("main.inbox"))

    return render_template("message_compose.html", recipient=recipient)


@main_bp.route("/account/password", methods=["GET", "POST"])
@login_required
def change_password():
    if request.method == "POST":
        current_pw = request.form.get("current_password", "")
        new_pw = request.form.get("new_password", "")
        confirm_pw = request.form.get("confirm_password", "")

        if not current_user.check_password(current_pw):
            flash("Current password is incorrect.", "danger")
        elif not new_pw:
            flash("New password cannot be empty.", "danger")
        elif new_pw != confirm_pw:
            flash("New passwords do not match.", "danger")
        else:
            current_user.set_password(new_pw)
            db.session.commit()
            flash("Password updated.", "success")
            return redirect(url_for("main.edit_profile"))
    return render_template("change_password.html")


@main_bp.route("/account/comments")
@login_required
def user_view_comments():
    """
    Current user's own posts that have at least one comment.
    Sort: newest|oldest (by post date) or most|least (by comment count).
    Optional type filter: all|joke|meme|clip
    """
    sort = (request.args.get("sort") or "newest").strip().lower()
    if sort not in ("newest", "oldest", "most", "least"):
        sort = "newest"
    type_filter = (request.args.get("type") or "all").strip().lower()
    if type_filter not in ("all", "joke", "meme", "clip"):
        type_filter = "all"

    cc = (
        db.session.query(
            Comment.joke_id.label("joke_id"),
            func.count(Comment.id).label("comment_count"),
            func.max(Comment.created_at).label("last_comment_at"),
        )
        .group_by(Comment.joke_id)
        .having(func.count(Comment.id) > 0)
        .subquery()
    )

    q = (
        db.session.query(
            Joke,
            cc.c.comment_count,
            cc.c.last_comment_at,
        )
        .join(cc, Joke.id == cc.c.joke_id)
        .filter(Joke.user_id == current_user.id)
    )

    if type_filter == "meme":
        q = q.filter(Joke.is_meme.is_(True))
    elif type_filter == "clip":
        q = q.filter(Joke.is_clip.is_(True))
    elif type_filter == "joke":
        q = q.filter(Joke.is_meme.is_(False), Joke.is_clip.is_(False))

    if sort == "oldest":
        q = q.order_by(Joke.created_at.asc(), Joke.id.asc())
    elif sort == "most":
        q = q.order_by(cc.c.comment_count.desc(), Joke.created_at.desc())
    elif sort == "least":
        q = q.order_by(cc.c.comment_count.asc(), Joke.created_at.desc())
    else:  # newest
        q = q.order_by(Joke.created_at.desc(), Joke.id.desc())

    rows = q.limit(500).all()
    joke_ids = [joke.id for joke, _, _ in rows]
    try:
        from .comment_reads import unseen_comment_joke_ids

        unseen_ids = unseen_comment_joke_ids(current_user.id, joke_ids)
    except Exception:
        current_app.logger.exception("unseen_comment_joke_ids failed")
        unseen_ids = set()

    items = [
        {
            "joke": joke,
            "comment_count": int(count or 0),
            "last_comment_at": last_at,
            "has_unseen": joke.id in unseen_ids,
        }
        for joke, count, last_at in rows
    ]

    return render_template(
        "user_view_comments.html",
        items=items,
        sort=sort,
        type_filter=type_filter,
        has_any_unseen=bool(unseen_ids),
        noindex=True,
    )


@main_bp.route("/account/comments/mark-all-seen", methods=["POST"])
@login_required
def user_mark_all_comments_seen():
    """Clear unseen-comment glow for all of the current user's posts."""
    try:
        from .comment_reads import mark_all_joke_comments_seen

        n = mark_all_joke_comments_seen(current_user.id)
        if n:
            flash("All comments marked as seen.", "success")
        else:
            flash("Nothing to mark as seen.", "info")
    except Exception:
        current_app.logger.exception("mark_all_joke_comments_seen failed")
        flash("Could not mark comments as seen. Try again.", "danger")
    return redirect(url_for("main.user_view_comments"))


@main_bp.route("/jokes/<int:joke_id>/follow", methods=["POST"])
@login_required
def follow_joke_route(joke_id):
    joke = Joke.query.get_or_404(joke_id)
    if joke.review_status != "approved" or joke.is_quarantined:
        abort(404)
    try:
        from .follows import follow_joke

        follow_joke(current_user.id, joke.id)
        flash("Following this post — you’ll get a cyan alert when it gets new comments.", "success")
    except Exception:
        current_app.logger.exception("follow_joke failed joke=%s", joke_id)
        flash("Could not follow this post.", "danger")
    return redirect(url_for("main.joke_detail", joke_id=joke.id))


@main_bp.route("/jokes/<int:joke_id>/unfollow", methods=["POST"])
@login_required
def unfollow_joke_route(joke_id):
    joke = Joke.query.get_or_404(joke_id)
    try:
        from .follows import unfollow_joke

        unfollow_joke(current_user.id, joke.id)
        flash("Unfollowed.", "info")
    except Exception:
        current_app.logger.exception("unfollow_joke failed joke=%s", joke_id)
        flash("Could not unfollow this post.", "danger")
    return redirect(url_for("main.joke_detail", joke_id=joke.id))


@main_bp.route("/account/followed")
@login_required
def user_followed_jokes():
    from .follows import list_followed_jokes

    items = list_followed_jokes(current_user.id)
    has_any_unseen = any(i.get("has_unseen") for i in items)
    return render_template(
        "followed_jokes.html",
        items=items,
        has_any_unseen=has_any_unseen,
        noindex=True,
    )


@main_bp.route("/account/followed/mark-all-seen", methods=["POST"])
@login_required
def user_mark_all_followed_seen():
    try:
        from .follows import mark_all_followed_seen

        n = mark_all_followed_seen(current_user.id)
        if n:
            flash("All followed posts marked as seen.", "success")
        else:
            flash("You are not following any posts.", "info")
    except Exception:
        current_app.logger.exception("mark_all_followed_seen failed")
        flash("Could not mark followed posts as seen.", "danger")
    return redirect(url_for("main.user_followed_jokes"))


@main_bp.route("/account/followed/unfollow", methods=["POST"])
@login_required
def user_unfollow_selected():
    """Bulk unfollow from Followed Jokes page (selected checkboxes)."""
    raw = request.form.getlist("joke_ids")
    joke_ids = []
    for x in raw:
        try:
            joke_ids.append(int(x))
        except (TypeError, ValueError):
            continue
    try:
        from .follows import unfollow_jokes

        n = unfollow_jokes(current_user.id, joke_ids)
        if n:
            flash(f"Unfollowed {n} post{'s' if n != 1 else ''}.", "success")
        else:
            flash("No followed posts selected.", "info")
    except Exception:
        current_app.logger.exception("user_unfollow_selected failed")
        flash("Could not unfollow selected posts.", "danger")
    return redirect(url_for("main.user_followed_jokes"))


@main_bp.route("/messages/block/<int:user_id>", methods=["POST"])
@login_required
def block_user(user_id):
    if user_id == current_user.id:
        flash("Blocking yourself is just called being online.", "warning")
        return redirect(url_for("main.inbox"))

    existing = MessageBlock.query.filter_by(
        blocker_id=current_user.id,
        blocked_id=user_id,
    ).first()

    if not existing:
        block = MessageBlock(blocker_id=current_user.id, blocked_id=user_id)
        db.session.add(block)
        db.session.commit()

    flash("User blocked from messaging you.", "success")
    return redirect(request.referrer or url_for("main.inbox"))


def _moderator_system_user() -> User:
    """Shared system account for automated moderator DMs."""
    import secrets

    moderator = User.query.filter_by(username="Moderator").first()
    if not moderator:
        moderator = User(
            username="Moderator",
            email="moderator@bannedfromheaven.local",
            needs_moderator=False,
        )
        moderator.set_password(secrets.token_urlsafe(32))
        db.session.add(moderator)
        db.session.flush()
    return moderator


@main_bp.route("/moderation/ban/<int:user_id>", methods=["POST"])
@main_bp.route("/moderation/ban24/<int:user_id>", methods=["POST"])
@moderator_required
def moderator_ban_user(user_id):
    user = User.query.get_or_404(user_id)

    if user.id == current_user.id:
        flash("You can't ban yourself.", "warning")
        return redirect(
            request.referrer or url_for("main.user_profile", username=user.username)
        )

    if user.is_admin and not current_user.is_admin:
        flash("You can't ban an admin.", "danger")
        return redirect(
            request.referrer or url_for("main.user_profile", username=user.username)
        )

    period = (request.form.get("period") or "24h").strip().lower()
    custom_hours = request.form.get("custom_hours", type=int)
    preset_reason = (request.form.get("preset_reason") or "").strip()
    custom_reason = (request.form.get("reason") or "").strip()
    
    # Combine preset + custom reasons if both provided
    reasons = []
    if preset_reason and preset_reason != "Other":
        reasons.append(preset_reason)
    if custom_reason:
        reasons.append(custom_reason)
    reason = " · ".join(reasons) if reasons else "Violation of site rules"

    now = datetime.utcnow()
    if period == "24h":
        user.ban_until = now + timedelta(hours=24)
        action_label = "24h ban"
    elif period == "48h":
        user.ban_until = now + timedelta(hours=48)
        action_label = "48h ban"
    elif period == "7d":
        user.ban_until = now + timedelta(days=7)
        action_label = "7d ban"
    elif period == "30d":
        user.ban_until = now + timedelta(days=30)
        action_label = "30d ban"
    elif period == "permanent":
        user.ban_until = now + timedelta(days=3650)
        action_label = "Permanent ban"
    elif period == "custom" and custom_hours and custom_hours > 0:
        user.ban_until = now + timedelta(hours=custom_hours)
        action_label = f"{custom_hours}h ban"
    elif period == "clear":
        user.ban_until = None
        user.ban_reason = None
        action_label = "Clear ban"
    else:
        user.ban_until = now + timedelta(hours=24)
        action_label = "24h ban"

    if user.ban_until:
        user.ban_reason = reason[:255]
        user.banned_by_id = current_user.id
        user.banned_at = now

        # Send DM notice to user
        try:
            mod_bot = _moderator_system_user()
            until_str = user.ban_until.strftime("%d-%m-%Y %H:%M UTC") if period != "permanent" else "Permanent"
            dm = Message(
                sender_id=mod_bot.id,
                recipient_id=user.id,
                subject="Account Suspension Notice",
                body=(
                    f"Hello {user.username},\n\n"
                    f"Your account has been suspended until {until_str}.\n\n"
                    f"Reason: {user.ban_reason}\n\n"
                    f"While suspended, you can browse the site but submitting jokes, commenting, and voting are disabled.\n"
                ),
            )
            db.session.add(dm)
        except Exception:
            current_app.logger.exception("Failed to send ban DM notice")

    note = AdminNotification(
        action=action_label,
        message=f"{current_user.username} applied {action_label} to {user.username}. Reason: {reason}",
        performed_by_id=current_user.id,
        target_user_id=user.id,
    )
    db.session.add(note)
    db.session.commit()
    flash(f"User {user.username} ban updated ({action_label}).", "success")
    return redirect(
        request.referrer or url_for("main.user_profile", username=user.username)
    )


@main_bp.route("/moderation/unban/<int:user_id>", methods=["POST"])
@moderator_required
def moderator_unban_user(user_id):
    user = User.query.get_or_404(user_id)
    user.ban_until = None
    user.ban_reason = None
    note = AdminNotification(
        action="Clear ban",
        message=f"{current_user.username} lifted ban for {user.username}.",
        performed_by_id=current_user.id,
        target_user_id=user.id,
    )
    db.session.add(note)
    db.session.commit()
    flash(f"Ban lifted for {user.username}.", "success")
    return redirect(request.referrer or url_for("main.moderators_room"))


def get_sockpuppet_matches(limit: int = 35) -> list[dict]:
    """Find IP addresses shared by multiple users, requiring recurrent logins to eliminate admin-assist false positives."""
    from collections import defaultdict
    from .models import LoginAudit, User

    # Query all logins per user per IP
    rows = (
        db.session.query(
            LoginAudit.user_id,
            LoginAudit.ip,
            func.count(LoginAudit.id).label("cnt")
        )
        .filter(LoginAudit.user_id.isnot(None), LoginAudit.ip.isnot(None), LoginAudit.ip != "")
        .group_by(LoginAudit.user_id, LoginAudit.ip)
        .all()
    )

    user_totals = defaultdict(int)
    user_ips = defaultdict(dict)
    for uid, ip, cnt in rows:
        user_totals[uid] += cnt
        user_ips[uid][ip] = cnt

    # Significant IP Rule:
    # An account is linked to an IP if:
    # 1) User logged in 2+ times from this IP (recurrent)
    # OR
    # 2) Account has <= 3 total logins ever and logged in from this IP (e.g. brand new alt)
    # If an established account has 10+ logins elsewhere and only 1 isolated login on an IP (e.g. admin assist / tech support), it is excluded.
    significant_user_ips = defaultdict(set)
    for uid, ips in user_ips.items():
        tot = user_totals[uid]
        for ip, cnt in ips.items():
            if cnt >= 2 or (tot <= 3 and cnt >= 1):
                significant_user_ips[uid].add(ip)

    ip_to_users = defaultdict(set)
    for uid, ips in significant_user_ips.items():
        for ip in ips:
            ip_to_users[ip].add(uid)

    all_user_ids = set()
    for uids in ip_to_users.values():
        if len(uids) > 1:
            all_user_ids.update(uids)

    test_account_names = ("supergalley", "qwertyuiop", "wasp", "vapeman")
    users_by_id = {
        u.id: u for u in User.query.filter(User.id.in_(all_user_ids)).all()
        if not any(name in u.username.lower() for name in test_account_names)
    }

    clusters = []
    for ip, uids in ip_to_users.items():
        if len(uids) < 2:
            continue
        cluster_users = [users_by_id[uid] for uid in uids if uid in users_by_id]
        if len(cluster_users) < 2:
            continue
        has_banned = any(u.is_banned() for u in cluster_users)
        has_questionable = any(u.needs_moderator or u.duplicate_appeals_banned or u.active_warning_count() > 0 for u in cluster_users)
        clusters.append({
            "ip": ip,
            "user_count": len(cluster_users),
            "users": cluster_users,
            "has_banned": has_banned,
            "has_questionable": has_questionable,
        })

    # Sort clusters: those with banned/questionable users first, then by cluster size
    clusters.sort(key=lambda c: (c["has_banned"], c["has_questionable"], c["user_count"]), reverse=True)
    return clusters[:limit]


def get_mod_team_stats() -> list[dict]:
    """Calculate moderation action leaderboard from AdminNotification."""
    from .models import AdminNotification, User
    from sqlalchemy import func

    rows = (
        db.session.query(
            AdminNotification.performed_by_id,
            func.count(AdminNotification.id).label("total_actions"),
            func.sum(case((AdminNotification.action.like("%ban%"), 1), else_=0)).label("ban_count"),
            func.sum(case((AdminNotification.action.like("%Quarantine%"), 1), else_=0)).label("quarantine_count"),
            func.sum(case((or_(AdminNotification.action.like("%resolved%"), AdminNotification.action.like("%dupe%")), 1), else_=0)).label("dupe_count"),
            func.sum(case((AdminNotification.action.like("%Warning%"), 1), else_=0)).label("warn_count"),
        )
        .group_by(AdminNotification.performed_by_id)
        .order_by(func.count(AdminNotification.id).desc())
        .all()
    )

    stats = []
    for r in rows:
        u = User.query.get(r[0])
        if u:
            stats.append({
                "user": u,
                "total": r[1] or 0,
                "bans": r[2] or 0,
                "quarantines": r[3] or 0,
                "dupes": r[4] or 0,
                "warnings": r[5] or 0,
            })
    return stats


@main_bp.route("/moderation/users/<int:user_id>/strike-summary")
@moderator_required
def user_strike_summary(user_id):
    from .models import UserWarning

    User.query.get_or_404(user_id)
    count, latest = db.session.query(func.count(UserWarning.id), func.max(UserWarning.created_at)).filter(
        UserWarning.user_id == user_id, UserWarning.is_active.is_(True)
    ).one()
    downvotes = upvotes = 0
    if latest:
        downvotes, upvotes = db.session.query(
            func.coalesce(func.sum(case((Vote.value < 0, 1), else_=0)), 0),
            func.coalesce(func.sum(case((Vote.value > 0, 1), else_=0)), 0),
        ).join(Joke, Joke.id == Vote.joke_id).filter(
            Vote.user_id == user_id, Vote.user_id != Joke.user_id,
            Vote.created_at >= latest, Vote.created_at <= datetime.utcnow(),
        ).one()
    response = jsonify(
        active_strikes=count,
        last_strike_at=latest.isoformat() + "Z" if latest else None,
        last_strike_label=latest.strftime("%H:%M %d-%m-%y") if latest else None,
        downvotes=int(downvotes), upvotes=int(upvotes),
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@main_bp.route("/moderation/warn/<int:user_id>", methods=["POST"])
@moderator_required
def moderator_warn_user(user_id):
    """Issue a formal warning strike to a user."""
    from .models import UserWarning

    user = User.query.get_or_404(user_id)
    if user.id == current_user.id:
        flash("You cannot warn yourself.", "warning")
        return redirect(request.referrer or url_for("main.user_profile", username=user.username))

    if user.is_admin and not current_user.is_admin:
        flash("You cannot issue a warning to an administrator.", "danger")
        return redirect(request.referrer or url_for("main.user_profile", username=user.username))

    preset = (request.form.get("preset_reason") or "").strip()
    custom = (request.form.get("reason") or "").strip()
    notes = (request.form.get("notes") or "").strip()
    auto_ban = (request.form.get("auto_ban") or "").strip() in ("1", "true", "on", "yes")

    reasons = []
    if preset and preset != "Other":
        reasons.append(preset)
    if custom:
        reasons.append(custom)
    reason = " · ".join(reasons) if reasons else "Violation of community standards"

    warning = UserWarning(
        user_id=user.id,
        issuer_id=current_user.id,
        reason=reason[:255],
        notes=notes or None,
        is_active=True,
    )
    db.session.add(warning)
    db.session.flush()

    active_strikes = user.active_warning_count()

    # If 3 or more strikes (or auto_ban chosen), apply 24h suspension automatically
    applied_ban = False
    if active_strikes >= 3 or auto_ban:
        user.ban_until = datetime.utcnow() + timedelta(hours=24)
        user.ban_reason = f"Accumulated {active_strikes} warning strikes: {reason[:120]}"
        user.banned_by_id = current_user.id
        user.banned_at = datetime.utcnow()
        applied_ban = True

    # Send formal DM notice
    try:
        mod_bot = _moderator_system_user()
        ban_msg = "\n\n⛔ As you have reached 3 strikes (or a severe infraction), your account has also been suspended for 24 hours." if applied_ban else ""
        dm = Message(
            sender_id=mod_bot.id,
            recipient_id=user.id,
            subject=f"Official Warning (Strike #{active_strikes}/3)",
            body=(
                f"Hello {user.username},\n\n"
                f"You have been issued a formal moderator warning strike (#{active_strikes}/3).\n\n"
                f"Reason: {reason}\n"
                f"{f'Details: {notes}' if notes else ''}\n\n"
                f"Please adhere to the community guidelines. Reaching 3 strikes results in automatic account suspension.{ban_msg}"
            ),
        )
        db.session.add(dm)
    except Exception:
        current_app.logger.exception("Failed to send warning DM")

    note = AdminNotification(
        action=f"Warning #{active_strikes}",
        message=f"{current_user.username} gave strike #{active_strikes} to {user.username}. Reason: {reason}" + (" (24h ban triggered)" if applied_ban else ""),
        performed_by_id=current_user.id,
        target_user_id=user.id,
    )
    db.session.add(note)
    db.session.commit()

    if applied_ban:
        flash(f"Warning strike #{active_strikes} issued to {user.username} and 24h ban applied.", "warning")
    else:
        flash(f"Warning strike #{active_strikes} issued to {user.username}.", "success")
    return redirect(request.referrer or url_for("main.user_profile", username=user.username))


@main_bp.route("/moderation/warnings/<int:warning_id>/dismiss", methods=["POST"])
@moderator_required
def moderator_dismiss_warning(warning_id):
    from .models import UserWarning

    warning = UserWarning.query.get_or_404(warning_id)
    warning.is_active = False
    note = AdminNotification(
        action="Dismiss warning",
        message=f"{current_user.username} dismissed warning #{warning.id} for {warning.user.username if warning.user else 'user'}.",
        performed_by_id=current_user.id,
        target_user_id=warning.user_id,
    )
    db.session.add(note)
    db.session.commit()
    flash("Warning strike dismissed.", "info")
    return redirect(request.referrer or url_for("main.moderators_room"))


MODERATION_REJECTION_REASONS = (
    "Rubbish", "Illegal", "Repeat Post", "Wrong Category", "Not A Joke",
    "Low Effort", "Shitty Bandwagon", "Wasp-Like", "Spam",
)


def moderation_queue_context(kind):
    from .models import JokeDupePair

    unseen_reviews, unseen_duplicates = moderation_notification_queries()
    if kind == "review":
        pending = Joke.query.filter_by(review_status="pending", is_quarantined=False)
        order = (Joke.created_at.asc(), Joke.id.asc())
        item = unseen_reviews.order_by(*order).first() or pending.order_by(*order).first()
        return dict(queue_kind=kind, review_item=item, review_total=pending.count(),
                    rejection_reasons=MODERATION_REJECTION_REASONS)
    pending = pending_duplicate_queue()
    order = (JokeDupePair.score.desc(), JokeDupePair.created_at.asc(), JokeDupePair.id.asc())
    pair = unseen_duplicates.order_by(*order).first() or pending.order_by(*order).first()
    return dict(queue_kind=kind, dupe_pair=pair, dupe_total=pending.count(),
                dupe_high_total=pending.filter(JokeDupePair.score >= 0.90).count(),
                dupe_medium_total=pending.filter(JokeDupePair.score < 0.90).count(),
                dupe_newer=db.session.get(Joke, pair.joke_newer_id) if pair else None,
                dupe_older=db.session.get(Joke, pair.joke_older_id) if pair else None)


def render_moderation_queues():
    return {name: render_template("moderation_queue.html", **moderation_queue_context(name))
            for name in ("review", "duplicates")}


def moderation_queue_result(message="", kind="review", status=200):
    if request.accept_mimetypes.best == "application/json":
        response = jsonify(
            message=message,
            error=message if status >= 400 else None,
            queues=render_moderation_queues(),
            notifications=inject_pending_review_count(),
        )
        response.headers["Cache-Control"] = "no-store"
        return response, status
    if message:
        flash(message, "success" if status == 200 else "info")
    anchor = "review-queue" if kind == "review" else "duplicates-queue"
    return redirect(url_for("main.moderators_room") + "#" + anchor)


@main_bp.route("/moderation/room/queues")
@moderator_required
def moderation_room_queues():
    return moderation_queue_result()


def get_serial_downvoters(now):
    """Rank current, non-self votes recorded in the trailing seven days."""
    cutoff = now - timedelta(days=7)
    downs = func.sum(case((Vote.value < 0, 1), else_=0))
    ups = func.sum(case((Vote.value > 0, 1), else_=0))
    rows = (
        db.session.query(User, downs.label("downs"), ups.label("ups"))
        .join(Vote, Vote.user_id == User.id)
        .join(Joke, Joke.id == Vote.joke_id)
        .filter(Vote.created_at >= cutoff, Vote.created_at <= now, Vote.user_id != Joke.user_id)
        .group_by(User.id).having(downs > 0)
        .order_by(downs.desc(), func.lower(User.username).asc(), User.id.asc())
        .limit(5).all()
    )
    entries = {u.id: dict(user=u, downvotes=int(d), upvotes=int(up),
                         downvote_percent=round(100 * d / (d + up)), jokes=[])
               for u, d, up in rows}
    if entries:
        month_cutoff = now - timedelta(days=30)
        totals = (
            db.session.query(
                Vote.user_id,
                func.sum(case((and_(Vote.value > 0, Vote.created_at >= month_cutoff), 1), else_=0)),
                func.sum(case((and_(Vote.value < 0, Vote.created_at >= month_cutoff), 1), else_=0)),
                ups, downs,
            )
            .join(Joke, Joke.id == Vote.joke_id)
            .filter(Vote.user_id.in_(entries), Vote.created_at <= now, Vote.user_id != Joke.user_id)
            .group_by(Vote.user_id).all()
        )
        for uid, month_up, month_down, all_up, all_down in totals:
            entry = entries[uid]
            entry["periods"] = [
                dict(label="Week (7 days)", upvotes=entry["upvotes"], downvotes=entry["downvotes"]),
                dict(label="Month (30 days)", upvotes=int(month_up), downvotes=int(month_down)),
                dict(label="All time", upvotes=int(all_up), downvotes=int(all_down)),
            ]
        votes = (
            db.session.query(Vote, Joke, User.username)
            .join(Joke, Joke.id == Vote.joke_id)
            .join(User, User.id == Joke.user_id)
            .filter(Vote.user_id.in_(entries), Vote.value < 0,
                    Vote.created_at >= cutoff, Vote.created_at <= now,
                    Vote.user_id != Joke.user_id)
            .order_by(Vote.created_at.desc(), Vote.id.desc()).all()
        )
        for vote, joke, author in votes:
            entries[vote.user_id]["jokes"].append(dict(joke=joke, voted_at=vote.created_at, author=author))
    return list(entries.values())


@main_bp.route("/moderation/room")
@moderator_required
def moderators_room():
    """Moderators Room: overview of active bans, warnings, sockpuppet detector, and mod noticeboard."""
    from .models import ModRoomMessage, AdminNotification, JokeDupePair, Joke, User, UserWarning

    now = datetime.utcnow()
    banned_users = (
        User.query.filter(User.ban_until.isnot(None), User.ban_until > now)
        .order_by(User.ban_until.asc())
        .all()
    )
    recent_bans = (
        User.query.filter(User.banned_at.isnot(None))
        .order_by(User.banned_at.desc())
        .limit(25)
        .all()
    )
    suspicious_users = (
        User.query.filter(or_(User.needs_moderator.is_(True), User.duplicate_appeals_banned.is_(True)))
        .order_by(User.id.desc())
        .limit(50)
        .all()
    )
    active_warnings = (
        UserWarning.query.filter_by(is_active=True)
        .order_by(UserWarning.created_at.desc())
        .limit(40)
        .all()
    )
    mod_messages = (
        ModRoomMessage.query.order_by(ModRoomMessage.is_pinned.desc(), ModRoomMessage.created_at.desc())
        .limit(50)
        .all()
    )
    recent_actions = (
        AdminNotification.query.order_by(AdminNotification.created_at.desc())
        .limit(40)
        .all()
    )
    team_members = (
        User.query.filter(or_(User.is_admin.is_(True), User.is_moderator.is_(True)))
        .order_by(User.is_admin.desc(), User.username.asc())
        .all()
    )

    sockpuppet_clusters = get_sockpuppet_matches(limit=25)
    mod_stats = get_mod_team_stats()


    return render_template(
        "moderation_room.html",
        queue_panels=render_moderation_queues(),
        serial_downvoters=get_serial_downvoters(now),
        banned_users=banned_users,
        recent_bans=recent_bans,
        suspicious_users=suspicious_users,
        active_warnings=active_warnings,
        mod_messages=mod_messages,
        recent_actions=recent_actions,
        team_members=team_members,
        sockpuppet_clusters=sockpuppet_clusters,
        noticeboard_reaction_types=REACTION_TYPES,
        mod_stats=mod_stats,
        now=now,
    )


@main_bp.route("/moderation/room/acknowledge", methods=["POST"])
@moderator_required
def acknowledge_moderation_notifications():
    if not current_user.is_admin:
        abort(403)
    from .models import ModerationAcknowledgement

    reviews, duplicates = moderation_notification_queries()
    for kind, query in (("review", reviews), ("duplicate", duplicates)):
        for finding in query.all():
            db.session.merge(ModerationAcknowledgement(kind=kind, finding_id=finding.id))
    db.session.add(AdminNotification(
        action="Acknowledge moderation notifications",
        message=f"{current_user.username} acknowledged current review and duplicate alerts for all moderators.",
        performed_by_id=current_user.id))
    db.session.commit()
    return moderation_queue_result("Current notifications cleared for all admins and moderators. Findings remain available for review.")


@main_bp.route("/moderation/room/messages", methods=["POST"])
@moderator_required
def mod_room_post_message():
    from .models import ModRoomMessage

    body = (request.form.get("body") or "").strip()
    if not body:
        flash("Message content cannot be empty.", "warning")
        return redirect(url_for("main.moderators_room"))

    is_pinned = (request.form.get("is_pinned") or "").strip() in ("1", "true", "on", "yes")
    msg = ModRoomMessage(
        user_id=current_user.id,
        body=body,
        is_pinned=is_pinned if current_user.is_admin or current_user.is_moderator else False,
    )
    db.session.add(msg)
    db.session.commit()
    flash("Moderator note posted.", "success")
    return redirect(url_for("main.moderators_room"))


@main_bp.route("/moderation/room/<target_kind>/<int:target_id>/react", methods=["POST"])
@moderator_required
def mod_room_react(target_kind, target_id):
    from .models import ModRoomMessage, ModRoomReply, ModRoomReaction

    wants_json = request.accept_mimetypes.best == "application/json"

    if target_kind not in ("notes", "replies"):
        abort(404)
    reaction_type = request.form.get("reaction_type", "")
    if reaction_type not in REACTION_TYPES:
        abort(400)
    model = ModRoomMessage if target_kind == "notes" else ModRoomReply
    target = model.query.get_or_404(target_id)
    target_filter = {"note_id" if target_kind == "notes" else "reply_id": target.id}
    existing = ModRoomReaction.query.filter_by(user_id=current_user.id, **target_filter).first()
    if existing and existing.reaction_type == reaction_type:
        db.session.delete(existing)
    elif existing:
        existing.reaction_type = reaction_type
    else:
        db.session.add(ModRoomReaction(user_id=current_user.id, reaction_type=reaction_type, **target_filter))
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        if wants_json:
            return jsonify(error="Your reaction changed in another request. Please try again."), 409
        flash("Your reaction changed in another request. Please try again.", "info")
    if wants_json:
        rows = db.session.query(
            ModRoomReaction.reaction_type, func.count(ModRoomReaction.id)
        ).filter_by(**target_filter).group_by(ModRoomReaction.reaction_type).all()
        mine = ModRoomReaction.query.filter_by(user_id=current_user.id, **target_filter).first()
        return jsonify(counts=dict(rows), user_reaction=mine.reaction_type if mine else None)
    note_id = target.id if target_kind == "notes" else target.note_id
    return redirect(url_for("main.moderators_room") + f"#mod-note-{note_id}")


@main_bp.route("/moderation/room/messages/<int:message_id>/reply", methods=["POST"])
@moderator_required
def mod_room_reply_message(message_id):
    from .models import ModRoomMessage, ModRoomReply

    note = ModRoomMessage.query.get_or_404(message_id)
    body = (request.form.get("body") or "").strip()
    if not body:
        flash("Reply content cannot be empty.", "warning")
    else:
        db.session.add(ModRoomReply(note=note, user_id=current_user.id, body=body))
        db.session.commit()
        flash("Reply posted.", "success")
    return redirect(url_for("main.moderators_room") + f"#mod-note-{note.id}")


@main_bp.route("/moderation/room/messages/<int:message_id>/unpin", methods=["POST"])
@moderator_required
def mod_room_unpin_message(message_id):
    from .models import ModRoomMessage

    msg = ModRoomMessage.query.get_or_404(message_id)
    if msg.user_id != current_user.id and not current_user.is_admin:
        abort(403)
    msg.is_pinned = False
    db.session.commit()
    flash("Note unpinned.", "success")
    return redirect(url_for("main.moderators_room") + "#mod-noticeboard")


@main_bp.route("/moderation/room/messages/<int:message_id>/delete", methods=["POST"])
@moderator_required
def mod_room_delete_message(message_id):
    from .models import ModRoomMessage

    msg = ModRoomMessage.query.get_or_404(message_id)
    if msg.user_id != current_user.id and not current_user.is_admin:
        abort(403)
    db.session.delete(msg)
    db.session.commit()
    flash("Note deleted.", "success")
    return redirect(url_for("main.moderators_room"))


@main_bp.route("/moderation/users/<int:user_id>/toggle-appeal-ban", methods=["POST"])
@moderator_required
def toggle_user_appeal_ban(user_id):
    user = User.query.get_or_404(user_id)
    user.duplicate_appeals_banned = not bool(user.duplicate_appeals_banned)
    note = AdminNotification(
        action="Toggle appeal ban",
        message=f"{current_user.username} set duplicate_appeals_banned={user.duplicate_appeals_banned} for {user.username}.",
        performed_by_id=current_user.id,
        target_user_id=user.id,
    )
    db.session.add(note)
    db.session.commit()
    flash(f"Appeal privileges for {user.username} updated (banned={user.duplicate_appeals_banned}).", "info")
    return redirect(request.referrer or url_for("main.moderators_room"))


@main_bp.route("/moderation/users/<int:user_id>/toggle-review", methods=["POST"])
@moderator_required
def toggle_user_review(user_id):
    from .models import ModRoomMessage

    user = User.query.get_or_404(user_id)
    if user.is_admin or user.is_moderator:
        flash("Admin and moderator accounts cannot be placed into submission review.", "info")
        return redirect(request.referrer or url_for("main.user_profile", username=user.username))

    if not user.needs_moderator:
        reason = (request.form.get("reason") or "").strip()
        if not reason:
            preset = (request.form.get("preset_reason") or "").strip()
            reason = preset if preset else "Flagged by moderator for submission review."
        user.needs_moderator = True
        user.needs_mod_reason = reason
        user.needs_mod_by_id = current_user.id
        user.needs_mod_at = datetime.utcnow()
        action_msg = f"{current_user.username} placed {user.username} on 'Review All Jokes'. Reason: {reason}"
        flash(f"{user.username} is now on 'Review All Jokes'. All future posts will require moderator approval.", "warning")
    else:
        user.needs_moderator = False
        user.needs_mod_reason = None
        user.needs_mod_by_id = None
        user.needs_mod_at = None
        action_msg = f"{current_user.username} removed {user.username} from 'Review All Jokes' (marked as safe)."
        flash(f"{user.username} has been marked as safe. Future posts will go live immediately.", "success")

    note = AdminNotification(
        action="Toggle user moderation",
        message=action_msg,
        performed_by_id=current_user.id,
        target_user_id=user.id,
    )
    db.session.add(note)
    if user.needs_moderator:
        mod_msg = ModRoomMessage(
            user_id=current_user.id,
            body=f"🛡️ **Moderation Update**: {action_msg}",
        )
        db.session.add(mod_msg)
    db.session.commit()
    return redirect(request.referrer or url_for("main.user_profile", username=user.username))


@main_bp.route("/moderation/jokes/<int:joke_id>/toggle-author-review", methods=["POST"])
@moderator_required
def toggle_joke_author_review(joke_id):
    from .models import ModRoomMessage

    joke = Joke.query.get_or_404(joke_id)
    author = joke.author
    if not author:
        flash("This joke has no valid author account.", "danger")
        return redirect(url_for("main.joke_detail", joke_id=joke.id))
    if author.is_admin or author.is_moderator:
        flash("Admin and moderator accounts cannot be put into submission review from here.", "info")
        return redirect(url_for("main.joke_detail", joke_id=joke.id))

    if not author.needs_moderator:
        reason = (request.form.get("reason") or "").strip()
        if not reason:
            preset = (request.form.get("preset_reason") or "").strip()
            reason = preset if preset else f"Flagged from joke #{joke.id}"
        author.needs_moderator = True
        author.needs_mod_reason = reason
        author.needs_mod_by_id = current_user.id
        author.needs_mod_at = datetime.utcnow()
        action_msg = f"{current_user.username} placed {author.username} on 'Review All Jokes' from joke #{joke.id}. Reason: {reason}"
        flash(f"{author.username} is now questionable. All future posts will need moderator approval.", "warning")
    else:
        author.needs_moderator = False
        author.needs_mod_reason = None
        author.needs_mod_by_id = None
        author.needs_mod_at = None
        action_msg = f"{current_user.username} removed {author.username} from 'Review All Jokes' (marked as safe)."
        flash(f"{author.username} has been marked as safe. Future posts will go live immediately.", "success")

    note = AdminNotification(
        action="Toggle user moderation",
        message=action_msg,
        performed_by_id=current_user.id,
        target_user_id=author.id,
        target_joke_id=joke.id,
    )
    db.session.add(note)
    if author.needs_moderator:
        mod_msg = ModRoomMessage(
            user_id=current_user.id,
            body=f"🛡️ **Moderation Update**: {action_msg}",
        )
        db.session.add(mod_msg)
    db.session.commit()
    return redirect(url_for("main.joke_detail", joke_id=joke.id))

@main_bp.route("/moderation/quarantine")
@moderator_required
def moderation_quarantine():
    from .quarantine import quarantine_review_query
    from sqlalchemy.orm import joinedload
    items = quarantine_review_query(current_user).options(
        joinedload(QuarantinedJoke.joke).joinedload(Joke.author),
        joinedload(QuarantinedJoke.moderator),
    ).order_by(QuarantinedJoke.created_at.desc(), QuarantinedJoke.id.desc()).all()
    return render_template("moderation_quarantine.html", items=items)


@main_bp.route("/moderation/quarantine/<int:joke_id>/<action>", methods=["POST"])
@moderator_required
def moderation_quarantine_action(joke_id, action):
    from .quarantine import review_quarantined_joke
    message = review_quarantined_joke(joke_id, action, current_user)
    flash(message, "success" if action == "restore" else "warning")
    return redirect(url_for("main.moderation_quarantine"))


@main_bp.route("/moderation/jokes/<int:joke_id>/quarantine", methods=["POST"])
@moderator_required
def quarantine_joke(joke_id):
    from .models import QUARANTINE_REASONS

    joke = Joke.query.get_or_404(joke_id)
    # Already quarantined?
    if joke.is_quarantined:
        flash("This joke is already quarantined.", "info")
        return redirect(url_for("main.joke_detail", joke_id=joke.id))
    # Has been restored/locked by an admin? Mods can't quarantine again.
    if joke.quarantine_locked and not current_user.is_admin:
        flash(
            "This joke has already been reviewed and can't be quarantined again by moderators.",
            "info",
        )
        return redirect(url_for("main.joke_detail", joke_id=joke.id))

    # Mandatory reason(s)
    allowed = set(QUARANTINE_REASONS)
    picked = [
        r.strip()
        for r in request.form.getlist("reasons")
        if r and r.strip() in allowed
    ]
    if not picked:
        flash("Choose at least one quarantine reason.", "danger")
        return redirect(url_for("main.joke_detail", joke_id=joke.id))
    reasons_str = ",".join(picked)

    # Create or update quarantine record
    q = getattr(joke, "quarantine_record", None)
    if not q:
        q = QuarantinedJoke(
            joke_id=joke.id,
            original_title=joke.title,
            original_body=joke.body,
            original_category_id=joke.category_id,
            quarantined_by_id=current_user.id,
            reasons=reasons_str,
        )
        db.session.add(q)
    else:
        q.original_title = joke.title
        q.original_body = joke.body
        q.original_category_id = joke.category_id
        q.quarantined_by_id = current_user.id
        q.reasons = reasons_str
        q.restored_at = None
        q.permanently_deleted = False

    joke.is_quarantined = True
    joke.quarantined_at = datetime.utcnow()
    joke.quarantined_by_id = current_user.id
    note = AdminNotification(
        action="Quarantine joke",
        message=(
            f"{current_user.username} quarantined joke #{joke.id} by "
            f"{joke.author.username}. Reasons: {reasons_str}"
        ),
        performed_by_id=current_user.id,
        target_user_id=joke.user_id,
        target_joke_id=joke.id,
    )
    db.session.add(note)
    db.session.commit()
    from .media_storage import quarantine_joke_media
    quarantine_joke_media(joke)
    flash(
        f"Joke quarantined for independent moderator/admin review. Reasons: {reasons_str}",
        "warning",
    )
    return redirect(url_for("main.index"))


@main_bp.route("/moderation/quarantine-media/<kind>/<path:filename>")
@moderator_required
def quarantine_media(kind, filename):
    """Serve quarantined meme/clip media only to logged-in admins & moderators."""
    from .media_storage import MEDIA_KINDS, quarantine_folder_for
    if kind not in MEDIA_KINDS:
        abort(404)
    clean_name = os.path.basename(filename or "")
    if not clean_name or clean_name != filename:
        abort(404)
    folder = quarantine_folder_for(kind)
    resp = send_from_directory(folder, clean_name, conditional=True)
    resp.headers["Cache-Control"] = "private, no-store, max-age=0"
    return resp


_REPORT_RATE_BUCKETS: dict[str, list[float]] = {}
_REPORT_RATE_LIMIT = 10
_REPORT_RATE_WINDOW_SEC = 3600


@main_bp.route("/jokes/<int:joke_id>/report", methods=["POST"])
def report_joke(joke_id):
    """Public or logged-in joke report endpoint; sends details as a Message to supergalley."""
    import re
    import time
    from .models import JokeReport
    from .security import get_client_ip

    is_json = (
        request.is_json
        or request.headers.get("X-Requested-With") == "XMLHttpRequest"
        or request.accept_mimetypes.best == "application/json"
    )

    def _err(msg: str, status: int = 400):
        if is_json:
            return jsonify({"ok": False, "error": msg}), status
        flash(msg, "danger")
        return redirect(request.referrer or url_for("main.index"))

    joke = Joke.query.get(joke_id)
    if (
        not joke
        or joke.review_status != "approved"
        or joke.is_quarantined
        or (joke.joke_auth_users_only and not current_user.is_authenticated)
    ):
        return _err("Post not found.", 404)

    data = request.get_json(silent=True) if request.is_json else request.form
    # Honeypot trap for bots
    if (data.get("website") or "").strip():
        if is_json:
            return jsonify({"ok": True, "message": "Thank you. Your report has been received."})
        flash("Thank you. Your report has been received.", "success")
        return redirect(request.referrer or url_for("main.index"))

    # Per-IP rate limit (10 reports / hour)
    ip = get_client_ip() or "unknown"
    now_ts = time.time()
    bucket = [t for t in _REPORT_RATE_BUCKETS.get(ip, []) if now_ts - t < _REPORT_RATE_WINDOW_SEC]
    if len(bucket) >= _REPORT_RATE_LIMIT:
        return _err("Too many reports submitted recently. Please try again later.", 429)
    bucket.append(now_ts)
    _REPORT_RATE_BUCKETS[ip] = bucket

    reporter_name = (data.get("reporter_name") or "").strip()[:120]
    reporter_email = (data.get("reporter_email") or "").strip()[:180]
    description = (data.get("description") or "").strip()[:2000]

    if not reporter_name:
        return _err("Please enter your name.")
    if not reporter_email or not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", reporter_email):
        return _err("Please enter a valid email address.")
    if len(description) < 5:
        return _err("Please describe the problem (at least 5 characters).")

    recipient = (
        User.query.filter(func.lower(User.username) == "supergalley").first()
        or User.query.filter_by(is_admin=True).order_by(User.id.asc()).first()
    )
    if not recipient:
        return _err("Unable to route report right now.", 500)

    if current_user.is_authenticated:
        sender = current_user
        account_line = f"{current_user.username} (id #{current_user.id})"
    else:
        sender = User.query.filter_by(username="Moderator").first()
        if not sender:
            sender = User(
                username="Moderator",
                email="moderator@bannedfromheaven.local",
                needs_moderator=False,
            )
            sender.set_password(secrets.token_urlsafe(32))
            db.session.add(sender)
            db.session.flush()
        account_line = "Guest (not logged in)"

    joke_url = url_for("main.joke_detail", joke_id=joke.id, _external=True)
    cat_name = joke.category.name if joke.category else "Uncategorised"
    author_name = joke.author.username if joke.author else "Unknown"
    excerpt = (joke.body or "").strip()
    if len(excerpt) > 300:
        excerpt = excerpt[:297] + "..."
    if not excerpt:
        excerpt = "[Meme]" if joke.is_meme else ("[Clip]" if joke.is_clip else "[No text]")

    msg_body = (
        f"Report for Joke #{joke.id}\n"
        f"Link: {joke_url}\n"
        f"Category: {cat_name} | Author: {author_name}\n"
        f"---\n"
        f"Name: {reporter_name}\n"
        f"eMail: {reporter_email}\n"
        f"Account: {account_line}\n"
        f"IP: {ip}\n"
        f"---\n"
        f"Description of Problem:\n{description}\n"
        f"---\n"
        f"Post excerpt:\n{excerpt}"
    )

    msg = Message(
        sender_id=sender.id,
        recipient_id=recipient.id,
        subject=f"Report: Joke #{joke.id}",
        body=msg_body,
    )
    db.session.add(msg)

    if current_user.is_authenticated:
        db.session.add(
            JokeReport(
                joke_id=joke.id,
                reporter_id=current_user.id,
                reason="Web Report",
                details=f"Name: {reporter_name} | eMail: {reporter_email}\n{description}"[:1000],
                status="open",
            )
        )

    db.session.add(
        AdminNotification(
            action="Joke reported",
            message=(
                f"Joke #{joke.id} reported by {reporter_name} ({reporter_email}): "
                f"{description[:200]}"
            ),
            performed_by_id=sender.id,
            target_user_id=joke.user_id,
            target_joke_id=joke.id,
        )
    )
    db.session.commit()

    if is_json:
        return jsonify({"ok": True, "message": "Thank you. Your report has been sent to the site administrator."})
    flash("Thank you. Your report has been sent to the site administrator.", "success")
    return redirect(request.referrer or url_for("main.index"))

@main_bp.route("/moderation/review")
@moderator_required
def moderation_review():
    return redirect(url_for("main.moderators_room") + "#review-queue")


@main_bp.route("/moderation/categories", methods=["GET", "POST"])
@moderator_required
def moderation_categories():
    """
    Moderators suggest add/remove of categories and subcategories.
    Admins approve on Suggested Category Mods.
    """
    from .models import CategoryModSuggestion
    import re

    def _slug_preview(value: str) -> str:
        s = (value or "").strip().lower()
        s = re.sub(r"[^a-z0-9]+", "", s)
        return (s or "item")[:60]

    categories = Category.query.order_by(Category.name.asc()).all()
    subcategories_by_category = subcategories_by_category_map(categories)

    my_pending = (
        CategoryModSuggestion.query.filter_by(
            suggested_by_id=current_user.id, status="pending"
        )
        .order_by(CategoryModSuggestion.created_at.desc())
        .limit(30)
        .all()
    )

    if request.method == "POST":
        form = (request.form.get("form") or "").strip()
        note = (request.form.get("note") or "").strip()[:255] or None

        if form == "add":
            parent_raw = (request.form.get("parent_category_id") or "").strip()
            name = (request.form.get("proposed_name") or "").strip()
            if not name:
                flash("Enter a name for the suggested category/subcategory.", "danger")
                return redirect(url_for("main.moderation_categories"))
            if len(name) > 120:
                flash("Name is too long (max 120).", "danger")
                return redirect(url_for("main.moderation_categories"))

            if parent_raw in ("", "new", "0"):
                # New top-level category
                if Category.query.filter(
                    func.lower(Category.name) == name.lower()
                ).first():
                    flash(f"Category “{name}” already exists.", "warning")
                    return redirect(url_for("main.moderation_categories"))
                sug = CategoryModSuggestion(
                    suggested_by_id=current_user.id,
                    suggested_by_username=current_user.username,
                    action="add",
                    target_kind="category",
                    proposed_name=name,
                    note=note,
                    status="pending",
                )
            else:
                try:
                    parent_id = int(parent_raw)
                except (TypeError, ValueError):
                    flash("Invalid category selection.", "danger")
                    return redirect(url_for("main.moderation_categories"))
                parent = Category.query.get(parent_id)
                if not parent:
                    flash("Selected category not found.", "danger")
                    return redirect(url_for("main.moderation_categories"))
                if Subcategory.query.filter(
                    Subcategory.category_id == parent.id,
                    func.lower(Subcategory.name) == name.lower(),
                ).first():
                    flash(
                        f"Subcategory “{name}” already exists under {parent.name}.",
                        "warning",
                    )
                    return redirect(url_for("main.moderation_categories"))
                sug = CategoryModSuggestion(
                    suggested_by_id=current_user.id,
                    suggested_by_username=current_user.username,
                    action="add",
                    target_kind="subcategory",
                    proposed_name=name,
                    parent_category_id=parent.id,
                    parent_category_name=parent.name,
                    note=note,
                    status="pending",
                )
            db.session.add(sug)
            db.session.commit()
            flash(
                "Suggestion submitted for admin approval.",
                "success",
            )
            return redirect(url_for("main.moderation_categories"))

        if form == "remove":
            cat_raw = (request.form.get("remove_category_id") or "").strip()
            sub_raw = (request.form.get("remove_subcategory_id") or "").strip()
            try:
                cat_id = int(cat_raw) if cat_raw else None
            except (TypeError, ValueError):
                cat_id = None
            if not cat_id:
                flash("Select a category to remove (or remove a subcategory under it).", "danger")
                return redirect(url_for("main.moderation_categories"))
            cat = Category.query.get(cat_id)
            if not cat:
                flash("Category not found.", "danger")
                return redirect(url_for("main.moderation_categories"))

            # "main" or empty → remove whole category
            if sub_raw in ("", "main", "0"):
                sug = CategoryModSuggestion(
                    suggested_by_id=current_user.id,
                    suggested_by_username=current_user.username,
                    action="remove",
                    target_kind="category",
                    category_id=cat.id,
                    category_name=cat.name,
                    note=note,
                    status="pending",
                )
            else:
                try:
                    sub_id = int(sub_raw)
                except (TypeError, ValueError):
                    flash("Invalid subcategory selection.", "danger")
                    return redirect(url_for("main.moderation_categories"))
                sub = Subcategory.query.get(sub_id)
                if not sub or int(sub.category_id) != int(cat.id):
                    flash("Subcategory not found under that category.", "danger")
                    return redirect(url_for("main.moderation_categories"))
                sug = CategoryModSuggestion(
                    suggested_by_id=current_user.id,
                    suggested_by_username=current_user.username,
                    action="remove",
                    target_kind="subcategory",
                    category_id=cat.id,
                    category_name=cat.name,
                    subcategory_id=sub.id,
                    subcategory_name=sub.name,
                    note=note,
                    status="pending",
                )
            db.session.add(sug)
            db.session.commit()
            flash("Removal suggestion submitted for admin approval.", "success")
            return redirect(url_for("main.moderation_categories"))

        flash("Unknown form.", "danger")
        return redirect(url_for("main.moderation_categories"))

    return render_template(
        "moderation_categories.html",
        categories=categories,
        subcategories_by_category=subcategories_by_category,
        my_pending=my_pending,
    )


@main_bp.route("/moderation/duplicates", methods=["GET", "POST"])
@moderator_required
def moderation_duplicates():
    """Moderator queue: near-duplicate pairs + de-duplication action log."""
    from .models import JokeDupePair, DupeModerationLog

    if request.method == "GET" and request.args.get("view") != "log":
        return redirect(url_for("main.moderators_room") + "#duplicates-queue")

    # Admin-only: delete selected log lines
    if request.method == "POST" and request.form.get("form") == "dupe_log_delete":
        if not current_user.is_admin:
            abort(403)
        raw_ids = request.form.getlist("log_ids")
        ids = []
        for x in raw_ids:
            try:
                ids.append(int(x))
            except (TypeError, ValueError):
                continue
        if not ids:
            flash("No log entries selected.", "info")
        else:
            n = DupeModerationLog.query.filter(
                DupeModerationLog.id.in_(ids)
            ).delete(synchronize_session=False)
            db.session.commit()
            flash(f"Deleted {n} log entr{'y' if n == 1 else 'ies'}.", "success")
        return redirect(url_for("main.moderation_duplicates", view="log") + "#dupe-log")

    log_entries = (
        DupeModerationLog.query.order_by(DupeModerationLog.created_at.desc())
        .limit(500)
        .all()
    )
    return render_template(
        "moderation_duplicates.html",
        log_entries=log_entries,
    )


@main_bp.route("/moderation/duplicates/<int:pair_id>/<action>", methods=["POST"])
@moderator_required
def moderation_duplicates_action(pair_id, action):
    from .duplicates import resolve_dupe_pair
    from .models import JokeDupePair

    if action not in ("delete_newer", "not_dupe"):
        abort(400)
    pair = JokeDupePair.query.get_or_404(pair_id)
    from .quarantine import require_quarantine_access
    for joke_id in (pair.joke_older_id, pair.joke_newer_id):
        joke = db.session.get(Joke, joke_id)
        if joke and joke.is_quarantined:
            require_quarantine_access(joke)
            abort(409, description="Review quarantined posts from the Quarantine page first.")
    # Serialize pending-pair actions so two moderators cannot archive the same post twice.
    claimed = JokeDupePair.query.filter_by(id=pair.id, status="pending").update(
        {JokeDupePair.reviewed_by_id: current_user.id}, synchronize_session="fetch")
    if not claimed:
        db.session.rollback()
        return moderation_queue_result("This pair was already reviewed. Loaded the next pair.", "duplicates", 409)
    if action == "delete_newer" and not db.session.get(Joke, pair.joke_older_id):
        db.session.rollback()
        return moderation_queue_result(
            "The original post is no longer available. Mark this pair as Not Duplicate to clear it.",
            "duplicates", 400)
    msg = resolve_dupe_pair(pair, action=action, actor=current_user)
    return moderation_queue_result(msg, "duplicates")


@main_bp.route("/appeals/duplicate/<int:archived_id>", methods=["GET", "POST"])
@login_required
def appeal_duplicate(archived_id):
    """User appeal form for a joke archived as a duplicate."""
    from .models import ArchivedJoke, DuplicateAppeal

    archived = ArchivedJoke.query.get_or_404(archived_id)
    if archived.user_id != current_user.id and not current_user.is_admin:
        abort(403)
    if archived.archive_reason != "duplicate":
        flash("This archive entry is not a duplicate removal.", "warning")
        return redirect(url_for("main.inbox"))

    existing = (
        DuplicateAppeal.query.filter_by(archived_joke_id=archived.id)
        .order_by(DuplicateAppeal.created_at.desc())
        .first()
    )

    if getattr(current_user, "duplicate_appeals_banned", False):
        flash(
            "You are not allowed to submit duplicate appeals. Contact an admin if needed.",
            "danger",
        )
        return render_template(
            "appeal_duplicate.html",
            archived=archived,
            kept=Joke.query.get(archived.related_kept_joke_id)
            if archived.related_kept_joke_id
            else None,
            existing=existing,
            banned=True,
        )

    if request.method == "POST":
        if existing and existing.status == "pending":
            flash("You already have a pending appeal for this joke.", "info")
            return redirect(url_for("main.appeal_duplicate", archived_id=archived.id))
        if existing and existing.status == "upheld":
            flash("This joke was already restored.", "info")
            return redirect(url_for("main.index"))
        if existing and existing.status == "rejected":
            flash(
                "Your previous appeal was rejected. Contact an admin if you need a review.",
                "warning",
            )
            return redirect(url_for("main.inbox"))

        note = (request.form.get("body") or "").strip()
        if len(note) > 2000:
            note = note[:2000]
        appeal = DuplicateAppeal(
            archived_joke_id=archived.id,
            original_joke_id=archived.original_joke_id,
            user_id=current_user.id,
            kept_joke_id=archived.related_kept_joke_id,
            body=note or None,
            status="pending",
        )
        db.session.add(appeal)
        db.session.add(
            AdminNotification(
                action="Duplicate appeal",
                message=(
                    f"{current_user.username} appealed duplicate removal of "
                    f"joke #{archived.original_joke_id} (archive #{archived.id})."
                ),
                performed_by_id=current_user.id,
                target_user_id=current_user.id,
                target_joke_id=None,
            )
        )
        db.session.commit()
        flash("Appeal submitted. An admin will review it.", "success")
        return redirect(url_for("main.inbox"))

    kept = (
        Joke.query.get(archived.related_kept_joke_id)
        if archived.related_kept_joke_id
        else None
    )
    return render_template(
        "appeal_duplicate.html",
        archived=archived,
        kept=kept,
        existing=existing,
        banned=False,
    )


@main_bp.route("/api/internal/dupe-pairs", methods=["POST"])
def api_internal_dupe_pairs():
    """
    X4 worker ingest: POST JSON { "pairs": [ {older_id, newer_id, score, method, detail}, ... ] }
    Auth: X-BFH-Uploads-Secret (same as upload finalize) or X-BFH-Dupe-Secret.
    """
    expected = (
        (current_app.config.get("DUPE_WORKER_SECRET") or "").strip()
        or (current_app.config.get("UPLOADS_SHARED_SECRET") or "").strip()
    )
    if not expected:
        return jsonify({"ok": False, "error": "Worker secret not configured"}), 500
    got = (
        (request.headers.get("X-BFH-Dupe-Secret") or "").strip()
        or (request.headers.get("X-BFH-Uploads-Secret") or "").strip()
    )
    if got != expected:
        return jsonify({"ok": False, "error": "Forbidden"}), 403

    data = request.get_json(silent=True) or {}
    pairs = data.get("pairs") or []
    if not isinstance(pairs, list):
        return jsonify({"ok": False, "error": "pairs must be a list"}), 400
    if len(pairs) > 500:
        return jsonify({"ok": False, "error": "max 500 pairs per request"}), 400

    from .duplicates import ingest_dupe_pairs

    result = ingest_dupe_pairs(pairs)
    return jsonify({"ok": True, **result})
@main_bp.route("/moderation/review/<int:joke_id>/approve", methods=["POST"])
@moderator_required
def moderation_approve(joke_id):
    joke = db.session.get(Joke, joke_id)
    if joke and joke.is_quarantined:
        from .quarantine import require_quarantine_access
        require_quarantine_access(joke)
        abort(409, description="Review this post from the Quarantine page first.")
    if not joke or joke.review_status != "pending":
        return moderation_queue_result("That item was already reviewed. Loaded the next submission.", status=409)
    claimed = Joke.query.filter_by(id=joke.id, review_status="pending").update(
        {Joke.review_status: "approved", Joke.reviewed_at: datetime.utcnow(),
         Joke.reviewed_by_id: current_user.id}, synchronize_session="fetch")
    if not claimed:
        db.session.rollback()
        return moderation_queue_result("That item was already reviewed. Loaded the next submission.", status=409)
    existing_vote = Vote.query.filter_by(user_id=joke.user_id, joke_id=joke.id).first()
    if not existing_vote:
        db.session.add(Vote(user_id=joke.user_id, joke_id=joke.id, value=1))
        joke.score += 1
        joke.author.reputation += 1
    db.session.commit()
    return moderation_queue_result("Submission approved.")
@main_bp.route("/moderation/review/<int:joke_id>/reject", methods=["POST"])
@moderator_required
def moderation_reject(joke_id):
    joke = db.session.get(Joke, joke_id)
    if joke and joke.is_quarantined:
        from .quarantine import require_quarantine_access
        require_quarantine_access(joke)
        abort(409, description="Review this post from the Quarantine page first.")
    if not joke or joke.review_status != "pending":
        return moderation_queue_result("That item was already reviewed. Loaded the next submission.", status=409)
    allowed = MODERATION_REJECTION_REASONS
    reasons = [r for r in request.form.getlist("reasons") if r in allowed]
    if not reasons:
        if request.accept_mimetypes.best == "application/json":
            return jsonify(error="Select a rejection reason."), 400
        flash("Select a rejection reason.", "danger")
        return redirect(url_for("main.moderators_room") + "#review-queue")
    claimed = Joke.query.filter_by(id=joke.id, review_status="pending").update(
        {Joke.review_status: "rejected", Joke.reviewed_at: datetime.utcnow(),
         Joke.reviewed_by_id: current_user.id}, synchronize_session="fetch")
    if not claimed:
        db.session.rollback()
        return moderation_queue_result("That item was already reviewed. Loaded the next submission.", status=409)
    moderator = User.query.filter_by(username="Moderator").first()
    if not moderator:
        moderator = User(username="Moderator", email="moderator@bannedfromheaven.local", needs_moderator=False)
        moderator.set_password(secrets.token_urlsafe(32))
        db.session.add(moderator)
        db.session.flush()
    if joke.is_meme:
        category_label = "Meme"
    elif joke.is_clip:
        category_label = "Clip"
    else:
        category_label = "Joke"
    body = f"""Apologies, your joke has been rejected for the following reason(s):
{", ".join(reasons)}
{category_label}
{joke.body or ""}"""
    msg = Message(sender_id=moderator.id, recipient_id=joke.user_id, subject="Submission rejected", body=body)
    joke.review_status = "rejected"
    joke.reviewed_at = datetime.utcnow()
    joke.reviewed_by_id = current_user.id
    joke.reject_reasons = ", ".join(reasons)
    db.session.add(msg)
    db.session.commit()
    from .media_storage import delete_joke_media
    delete_joke_media(joke)
    return moderation_queue_result("Submission rejected and user notified.")

@main_bp.route("/messages/unblock/<int:user_id>", methods=["POST"])
@login_required
def unblock_user(user_id):
    if user_id == current_user.id:
        flash(
            "You don't need to unblock yourself, just log out like everyone else.",
            "warning",
        )
        return redirect(url_for("main.inbox"))

    existing = MessageBlock.query.filter_by(
        blocker_id=current_user.id,
        blocked_id=user_id,
    ).first()

    if existing:
        db.session.delete(existing)
        db.session.commit()
        flash("User unblocked.", "success")
    else:
        flash("This user wasn't blocked.", "info")

    return redirect(request.referrer or url_for("main.inbox"))
