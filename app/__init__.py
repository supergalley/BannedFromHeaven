# app/__init__.py
import os
import mimetypes
import secrets
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from flask import Flask, request, redirect, url_for, flash, session, jsonify, abort
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager, current_user
from urllib.parse import urlsplit, urlunsplit
from werkzeug.middleware.proxy_fix import ProxyFix

mimetypes.add_type("image/webp", ".webp")

LOGIN_FAIL_LIMIT = 8
LOGIN_FAIL_WINDOW = timedelta(minutes=10)
db = SQLAlchemy()
login_manager = LoginManager()


def _clean_canonical(url: str, *, force_host: str | None = None) -> str:
    """
    - strips query/fragment
    - strips default ports
    - keeps trailing slash only for site root
    - optionally rewrites host to the canonical apex (HTTPS)
    """
    p = urlsplit(url)
    host = (force_host or p.hostname or "").strip().lower()
    if host.startswith("www."):
        host = host[4:]
    netloc = host
    if not force_host and p.port and p.port not in (80, 443):
        netloc = f"{netloc}:{p.port}"
    path = p.path or "/"
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")
    scheme = "https" if force_host else (p.scheme or "https")
    if force_host:
        scheme = "https"
    return urlunsplit((scheme, netloc, path, "", ""))


def _env_bool(name: str, default=False) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def _getenv(*names, default="") -> str:
    """Return first non-empty env var from names (supports legacy + new names)."""
    for n in names:
        v = os.environ.get(n)
        if v is not None and str(v).strip() != "":
            return str(v)
    return default


def _normalize_base(url_or_host: str) -> str:
    """
    Accepts:
      - full URL: https://media.bannedfromheaven.com
      - hostname: media.bannedfromheaven.com
    Returns a clean base URL without trailing slash.
    """
    s = (url_or_host or "").strip()
    if not s:
        return ""
    s = s.rstrip("/")
    if "://" not in s:
        s = "https://" + s
    return s.rstrip("/")


def create_app():
    app = Flask(__name__)
    from datetime import timedelta

    app.config.setdefault("LOGIN_FAIL_LIMIT", 8)
    app.config.setdefault("LOGIN_FAIL_WINDOW", timedelta(minutes=10))
    # Trust Traefik headers (X-Forwarded-Proto / Host)
    app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1, x_host=1)
    # Core secrets / turnstile
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "fallback-key-change-me")
    app.config["UPLOADS_SHARED_SECRET"] = os.environ.get("UPLOADS_SHARED_SECRET", "")
    # Optional dedicated secret for X4 duplicate scanner; falls back to UPLOADS_SHARED_SECRET
    app.config["DUPE_WORKER_SECRET"] = os.environ.get("DUPE_WORKER_SECRET", "")
    app.config["TURNSTILE_SITE_KEY"] = os.environ.get("TURNSTILE_SITE_KEY", "")
    app.config["TURNSTILE_SECRET_KEY"] = os.environ.get("TURNSTILE_SECRET_KEY", "")
    # Outbound mail (local postfix / private mailserver)
    app.config["MAIL_SMTP_HOST"] = _getenv(
        "MAIL_SMTP_HOST", default="mail.supergalley.com"
    )
    app.config["MAIL_SMTP_PORT"] = int(_getenv("MAIL_SMTP_PORT", default="25") or "25")
    app.config["MAIL_FROM"] = _getenv(
        "MAIL_FROM", default="satan@bannedfromheaven.com"
    )
    app.config["MAIL_FROM_NAME"] = _getenv(
        "MAIL_FROM_NAME", default="BannedFromHeaven"
    )
    # Where to send "new user registered" notices (defaults to MAIL_FROM / satan@)
    app.config["MAIL_NOTIFY_TO"] = _getenv(
        "MAIL_NOTIFY_TO", default="satan@bannedfromheaven.com"
    )
    app.config["MAIL_VERIFY_CODE_MINUTES"] = int(
        _getenv("MAIL_VERIFY_CODE_MINUTES", default="30") or "30"
    )
    # Verbose dump when admins delete users / manage blacklist
    app.config["BANNING_LOG_PATH"] = _getenv(
        "BANNING_LOG_PATH", default="/data/banning.log"
    )
    # Cookie domains: bind to whatever host is used
    app.config["SESSION_COOKIE_DOMAIN"] = None
    app.config["REMEMBER_COOKIE_DOMAIN"] = None
    # HTTPS behind Traefik
    app.config["SESSION_COOKIE_SECURE"] = True
    app.config["REMEMBER_COOKIE_SECURE"] = True
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["REMEMBER_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    app.config["REMEMBER_COOKIE_SAMESITE"] = "Lax"
    app.config.setdefault("CSRF_ENABLED", True)
    app.config["CSRF_MASK_TOKENS"] = True
    app.config["HTML_COMPRESSION_ENABLED"] = _env_bool("BFH_HTML_COMPRESSION", default=True)
    app.config["PUBLIC_CACHE_ENABLED"] = _env_bool("BFH_PUBLIC_CACHE", default=True)
    app.config["PAGEVIEW_BUFFER_ENABLED"] = _env_bool("BFH_PAGEVIEW_BUFFER", default=True)
    app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 86400
    app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    # Read env (support BOTH your old compose names and the new stack names)
    domain = _getenv("DOMAIN", "domain", default="").strip()
    CANONICAL_HOST = (
        os.environ.get("CANONICAL_HOST") or domain or "bannedfromheaven.com"
    ).strip().lower()
    if CANONICAL_HOST.startswith("www."):
        CANONICAL_HOST = CANONICAL_HOST[4:]
    app.config["CANONICAL_HOST"] = CANONICAL_HOST
    app.config["PREFERRED_URL_SCHEME"] = "https"
    # Hostnames that must 301 to the canonical apex (keep path + query).
    # Traefik also 301s these; app-level is belt-and-braces if labels lag.
    CANONICAL_ALIAS_HOSTS = {
        h.strip().lower()
        for h in (
            os.environ.get("CANONICAL_ALIAS_HOSTS")
            or "jokes.supergalley.com,www.bannedfromheaven.com"
        ).split(",")
        if h.strip()
    }
    CANONICAL_ALIAS_HOSTS.add(f"www.{CANONICAL_HOST}")
    app.config["CANONICAL_ALIAS_HOSTS"] = CANONICAL_ALIAS_HOSTS

    @app.before_request
    def enforce_canonical_host_and_https():
        # Works because you already use ProxyFix(x_proto=1, x_host=1)
        preferred = (app.config.get("CANONICAL_HOST") or "").strip().lower()
        if not preferred:
            return
        host = (request.host.split(":")[0] or "").lower()
        scheme = (request.scheme or "https").lower()
        aliases = app.config.get("CANONICAL_ALIAS_HOSTS") or set()

        # Permanent redirect (HTTP 301) — what Google wants, not 302/307.
        if host != preferred and host in aliases:
            target = f"https://{preferred}{request.full_path}"
            return redirect(target.rstrip("?"), code=301)
        if host == preferred and scheme != "https":
            target = f"https://{preferred}{request.full_path}"
            return redirect(target.rstrip("?"), code=301)

    images = _getenv("IMAGES", "images", default="/data/uploads").rstrip("/")
    clips = _getenv("CLIPS", "clips", default="/data/clips").rstrip("/")
    thumbs = _getenv(
        "THUMBS", "THUMBNAILS", "thumbnails", default="/data/clip_thumbs"
    ).rstrip("/")
    jokedb = _getenv("JOKE_DB", "JOKEDB", "jokeDB", default="/data/jokes.db")
    # DB
    if jokedb.startswith("/"):
        app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:////{jokedb.lstrip('/')}"
    else:
        app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{jokedb}"
    # FOLDERS (keep these or gunicorn cries and dies)
    app.config["UPLOAD_FOLDER"] = images
    app.config["CLIPS_FOLDER"] = clips
    app.config["CLIP_THUMBS_FOLDER"] = thumbs
    app.config["QUARANTINE_FOLDER"] = _getenv(
        "QUARANTINE_DIR", default="/jokes/data/quarantine"
    ).rstrip("/")
    app.config["DOMAIN"] = domain
    # Site 1 is the VPS primary.  Site 2 is the x4 failover and publishes its
    # own media/upload hosts.  Invalid or absent values deliberately mean 1.
    active_site = "2" if _getenv("ACTIVESITE", default="1").strip() == "2" else "1"
    app.config["ACTIVESITE"] = active_site
    # ---- PUBLIC ASSET HOSTS ----
    # We will serve *all public media* from ONE base:
    #   - clips:        {ASSET_BASE}/clips/<file>
    #   - thumbs:       {ASSET_BASE}/clip_thumbs/<file>
    #   - images/memes: {ASSET_BASE}/uploads/<file>
    #
    # This avoids accidental "media.{DOMAIN}" nonsense on sandbox.
    # Preferred: MEDIA_BASE (full URL) or MEDIA_DOMAIN (hostname)
    media_base_raw = _getenv("MEDIA_BASE", default="").strip()
    media_domain = _getenv("MEDIA_DOMAIN", "MEDIA_HOST", default="").strip()
    if active_site == "2":
        media_base_raw = ""
        media_domain = f"media2.{domain}" if domain else "media2.bannedfromheaven.com"
    asset_base = ""
    if media_base_raw:
        asset_base = _normalize_base(media_base_raw)
    elif media_domain:
        asset_base = _normalize_base(media_domain)
    elif domain:
        # Last resort fallback only
        asset_base = _normalize_base(f"media.{domain}")
    else:
        asset_base = ""
    app.config["ASSET_BASE"] = asset_base
    # Backwards-compat variables if anything still uses them
    app.config["MEDIA_BASE"] = asset_base
    # KEEP upload_base for your future upload endpoint idea (NOT used for <img>/<video> URLs)
    upload_base_raw = _getenv("UPLOAD_BASE", default="").strip()
    upload_domain = _getenv("UPLOAD_DOMAIN", "UPLOAD_HOST", default="").strip()
    if active_site == "2":
        upload_base_raw = ""
        upload_domain = f"upload2.{domain}" if domain else "upload2.bannedfromheaven.com"
    upload_base = ""
    if upload_base_raw:
        upload_base = _normalize_base(upload_base_raw)
    elif upload_domain:
        upload_base = _normalize_base(upload_domain)
    elif domain:
        upload_base = _normalize_base(f"upload.{domain}")
    else:
        upload_base = ""
    app.config["UPLOAD_BASE"] = upload_base

    # Public URL prefixes (include correct subfolder)
    # These are the ones you should use in templates.
    def _join(base: str, path: str) -> str:
        base = (base or "").rstrip("/")
        path = (path or "").lstrip("/")
        if not base:
            return (
                "/" + path
            )  # local fallback (won't work unless your app serves these routes)
        return f"{base}/{path}"

    app.config["CLIPS_URL"] = _join(asset_base, "clips")
    app.config["THUMBS_URL"] = _join(asset_base, "clip_thumbs")
    app.config["UPLOADS_URL"] = _join(asset_base, "uploads")
    # Create folders
    os.makedirs(app.config["CLIPS_FOLDER"], exist_ok=True)
    os.makedirs(app.config["CLIP_THUMBS_FOLDER"], exist_ok=True)
    os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
    for qsub in ("uploads", "clips", "clip_thumbs"):
        try:
            os.makedirs(os.path.join(app.config["QUARANTINE_FOLDER"], qsub), exist_ok=True)
        except OSError:
            pass
    # Remember me
    app.config["REMEMBER_COOKIE_DURATION"] = timedelta(days=365)
    app.config["REMEMBER_COOKIE_REFRESH_EACH_REQUEST"] = True
    app.permanent_session_lifetime = timedelta(days=365)
    # Login manager
    login_manager.login_view = "auth.login"
    login_manager.session_protection = "strong"
    db.init_app(app)
    login_manager.init_app(app)
    # DB init + schema patch
    with app.app_context():
        from . import models  # noqa: F401

        # Gunicorn multi-worker race: two processes may both try CREATE TABLE.
        try:
            db.create_all()
        except Exception:
            # Table may already exist from a sibling worker — safe to continue.
            db.session.rollback()
        with db.engine.begin() as conn:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            vote_columns = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(votes)")}
            if "LatestVoteTime" not in vote_columns:
                conn.exec_driver_sql("ALTER TABLE votes ADD COLUMN LatestVoteTime DATETIME")
                conn.exec_driver_sql("UPDATE votes SET LatestVoteTime=created_at")
            conn.exec_driver_sql("CREATE INDEX IF NOT EXISTS ix_votes_latest_user ON votes(LatestVoteTime,user_id)")
        # create_all does not add indexes to existing tables. IF NOT EXISTS is
        # safe when both Gunicorn workers start at once.
        with db.engine.begin() as conn:
            for statement in (
                "CREATE INDEX IF NOT EXISTS ix_comments_joke_created ON comments (joke_id, created_at)",
                "CREATE INDEX IF NOT EXISTS ix_votes_joke_value ON votes (joke_id, value)",
                "CREATE INDEX IF NOT EXISTS ix_votes_positive_created_joke ON votes (created_at, joke_id, value) WHERE value > 0",
            ):
                conn.exec_driver_sql(statement)
        try:
            with db.engine.begin() as conn:
                conn.exec_driver_sql("""INSERT OR IGNORE INTO push_events
                    (event_key,user_id,kind,source_id,title,body,url,created_at)
                    SELECT 'joke-ten:' || id,user_id,'milestone',id,'','','',CURRENT_TIMESTAMP
                    FROM jokes WHERE score >= 10""")
        except Exception:
            db.session.rollback()
        try:
            from .sync_events import ensure_baseline
            with db.engine.begin() as conn:
                ensure_baseline(conn)
        except Exception:
            db.session.rollback()
        try:
            with db.engine.begin() as conn:
                cols = {
                    row[1]
                    for row in conn.exec_driver_sql(
                        "PRAGMA table_info(site_settings)"
                    ).fetchall()
                }
                if "newyear_force_enabled" not in cols:
                    conn.exec_driver_sql(
                        "ALTER TABLE site_settings ADD COLUMN newyear_force_enabled INTEGER DEFAULT 0"
                    )
                if "marquee_enabled" not in cols:
                    conn.exec_driver_sql(
                        "ALTER TABLE site_settings ADD COLUMN marquee_enabled "
                        "INTEGER DEFAULT 0"
                    )
                if "marquee_items_json" not in cols:
                    conn.exec_driver_sql(
                        "ALTER TABLE site_settings ADD COLUMN marquee_items_json TEXT"
                    )
                if "marquee_theme_json" not in cols:
                    conn.exec_driver_sql(
                        "ALTER TABLE site_settings ADD COLUMN marquee_theme_json TEXT"
                    )
                for formatting_table in ("jokes", "joke_drafts"):
                    formatting_cols = {row[1] for row in conn.exec_driver_sql(
                        f"PRAGMA table_info({formatting_table})"
                    ).fetchall()}
                    if formatting_cols and "body_format" not in formatting_cols:
                        conn.exec_driver_sql(f"ALTER TABLE {formatting_table} ADD COLUMN body_format TEXT")
                qcols = {
                    row[1]
                    for row in conn.exec_driver_sql(
                        "PRAGMA table_info(quarantined_jokes)"
                    ).fetchall()
                }
                if qcols and "reasons" not in qcols:
                    conn.exec_driver_sql(
                        "ALTER TABLE quarantined_jokes ADD COLUMN reasons VARCHAR(255)"
                    )
                ucols = {
                    row[1]
                    for row in conn.exec_driver_sql(
                        "PRAGMA table_info(users)"
                    ).fetchall()
                }
                if ucols and "PoliticsCountry" not in ucols:
                    conn.exec_driver_sql("ALTER TABLE users ADD COLUMN PoliticsCountry VARCHAR(3) NOT NULL DEFAULT 'UK'")
                if ucols and "PoliticsParty" not in ucols:
                    conn.exec_driver_sql("ALTER TABLE users ADD COLUMN PoliticsParty VARCHAR(16)")
                if ucols and "PoliticsReputation" not in ucols:
                    conn.exec_driver_sql("ALTER TABLE users ADD COLUMN PoliticsReputation INTEGER NOT NULL DEFAULT 0")
                if ucols and "last_activity_at" not in ucols:
                    conn.exec_driver_sql("ALTER TABLE users ADD COLUMN last_activity_at DATETIME")
                if ucols and "duplicate_appeals_banned" not in ucols:
                    conn.exec_driver_sql(
                        "ALTER TABLE users ADD COLUMN duplicate_appeals_banned "
                        "INTEGER DEFAULT 0"
                    )
                if ucols and "needs_mod_reason" not in ucols:
                    conn.exec_driver_sql(
                        "ALTER TABLE users ADD COLUMN needs_mod_reason VARCHAR(255)"
                    )
                if ucols and "needs_mod_by_id" not in ucols:
                    conn.exec_driver_sql(
                        "ALTER TABLE users ADD COLUMN needs_mod_by_id INTEGER REFERENCES users(id)"
                    )
                if ucols and "needs_mod_at" not in ucols:
                    conn.exec_driver_sql(
                        "ALTER TABLE users ADD COLUMN needs_mod_at DATETIME"
                    )
                # Subcategory FK columns (table itself created via create_all)
                for table_name in ("jokes", "joke_drafts", "archived_jokes"):
                    tcols = {
                        row[1]
                        for row in conn.exec_driver_sql(
                            f"PRAGMA table_info({table_name})"
                        ).fetchall()
                    }
                    if tcols and "subcategory_id" not in tcols:
                        conn.exec_driver_sql(
                            f"ALTER TABLE {table_name} "
                            "ADD COLUMN subcategory_id INTEGER"
                        )
                jcols = {
                    row[1]
                    for row in conn.exec_driver_sql(
                        "PRAGMA table_info(jokes)"
                    ).fetchall()
                }
                if jcols and "JokeAuthUsersOnly" not in jcols:
                    conn.exec_driver_sql(
                        "ALTER TABLE jokes "
                        "ADD COLUMN JokeAuthUsersOnly INTEGER NOT NULL DEFAULT 0"
                    )
        except Exception:
            db.session.rollback()
    # Site-wide CSRF token management and enforcement
    def _get_csrf_token() -> str:
        tok = session.get("csrf_token")
        if not tok:
            tok = secrets.token_urlsafe(32)
            session["csrf_token"] = tok
        if current_user.is_authenticated and not session.permanent:
            session.permanent = True
        from .csrf_tokens import mask_token
        return mask_token(tok) if app.config.get("CSRF_MASK_TOKENS", True) else tok

    @app.context_processor
    def inject_csrf_token():
        return dict(csrf_token=_get_csrf_token())

    _CSRF_EXEMPT_PATHS = frozenset(
        {
            "/api/uploads/finalize",
            "/api/uploads/verify-token",
            "/api/internal/dupe-pairs",
            "/hooks/tusd",
            "/api/v1/auth/login",
        }
    )

    @app.before_request
    def enforce_csrf():
        if not app.config.get("CSRF_ENABLED", True):
            return
        if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
            return
        path = request.path or ""
        if path in _CSRF_EXEMPT_PATHS:
            return
        # Mobile REST API using Bearer tokens is stateless (not cookie-authenticated)
        auth_hdr = request.headers.get("Authorization") or ""
        if path.startswith("/api/v1/") and auth_hdr.lower().startswith("bearer "):
            return
        # Routes that enforce their own dedicated CSRF token (auth recovery & arcade)
        ep = request.endpoint or ""
        if ep in ("auth.forgot_password", "auth.reset_password") or ep.startswith("games."):
            return

        expected = session.get("csrf_token") or ""
        provided = (
            request.headers.get("X-CSRFToken")
            or request.headers.get("X-CSRF-Token")
            or request.form.get("csrf_token")
            or ""
        )
        if not provided and request.is_json:
            body_json = request.get_json(silent=True)
            if isinstance(body_json, dict):
                provided = str(body_json.get("csrf_token") or "")

        from .csrf_tokens import valid_token
        if not valid_token(expected, provided):
            wants_json = (
                request.is_json
                or path.startswith("/api/")
                or request.headers.get("X-Requested-With") == "XMLHttpRequest"
                or request.accept_mimetypes.best == "application/json"
            )
            if wants_json:
                return jsonify({"ok": False, "error": "Invalid or missing CSRF token. Refresh the page and try again."}), 400
            flash("Your session expired or the security token was invalid. Please try again.", "warning")
            abort(400)
    # Inject unread DM count

    @app.context_processor
    def inject_quarantine_reasons():
        from .models import QUARANTINE_REASONS

        return dict(QUARANTINE_REASONS=QUARANTINE_REASONS)

    @app.context_processor
    def inject_seo_defaults():
        # Always advertise the apex host in canonical/og:url (never alias hosts)
        preferred = (app.config.get("CANONICAL_HOST") or "bannedfromheaven.com").strip()
        canonical_url = _clean_canonical(request.base_url, force_host=preferred)
        # default noindex if *any* query params exist (kills duplicates)
        noindex = bool(request.args)
        og_image = f"https://{preferred}/static/android-512.png"
        default_desc = (
            "Sickipedia style jokes, dark humour and offensive comedy on "
            "BannedFromHeaven.com — jokes, memes and clips."
        )
        default_title = (
            "BannedFromHeaven.com – Sickipedia Style Jokes, Dark Humour"
        )
        return dict(
            canonical_url=canonical_url,
            noindex=noindex,
            meta_description=default_desc,
            og_url=canonical_url,
            og_type="website",
            og_title=default_title,
            og_description=default_desc,
            og_image=og_image,
        )

    @app.context_processor
    def inject_unread_message_count():
        from .models import Message

        unread = 0
        if current_user.is_authenticated:
            unread = Message.query.filter_by(
                recipient_id=current_user.id,
                read_at=None,
                deleted_by_recipient=False,
            ).count()
        return dict(unread_message_count=unread)

    @app.context_processor
    def inject_announcements_marquee():
        """Public marquee under the logo (admin-managed)."""
        try:
            from .models import SiteSettings

            s = SiteSettings.get()
            enabled = bool(getattr(s, "marquee_enabled", False))
            items = s.get_marquee_items() if enabled else []
            theme = s.get_marquee_theme() if enabled else {}
            return dict(
                marquee_enabled=enabled and bool(items),
                marquee_items=items,
                marquee_theme=theme,
            )
        except Exception:
            return dict(marquee_enabled=False, marquee_items=[], marquee_theme={})

    # Seasonal flags
    @app.context_processor
    def inject_seasonal_flags():
        now = datetime.now(ZoneInfo("Europe/London"))
        show_christmas_snow = (now.month == 12 and now.day >= 1) or (
            now.month == 1 and now.day <= 6
        )
        if _env_bool("force_snow", default=False):
            show_christmas_snow = True
        try:
            from .models import SiteSettings

            settings = SiteSettings.get()
            force_newyear = bool(getattr(settings, "newyear_force_enabled", False))
        except Exception:
            force_newyear = False
        in_newyear_window = False
        entering_year = now.year + 1
        if now.month == 12:
            entering_year = now.year + 1
            if now.day == 31:
                in_newyear_window = (now.hour > 11) or (
                    now.hour == 11 and now.minute >= 30
                )
        elif now.month == 1:
            entering_year = now.year
            if now.day == 1:
                in_newyear_window = (now.hour < 23) or (
                    now.hour == 23 and now.minute <= 59
                )
        show_newyear_effects = force_newyear or in_newyear_window
        if force_newyear and not in_newyear_window:
            entering_year = now.year + 1
        return dict(
            show_christmas_logo=(now.month == 12 and 24 <= now.day <= 26),
            show_christmas_snow=show_christmas_snow,
            show_newyear_effects=show_newyear_effects,
            newyear_entering_year=entering_year,
        )

    @app.context_processor
    def inject_admin_notification_flag():
        from .models import AdminNotification

        unread = 0
        if current_user.is_authenticated and getattr(current_user, "is_admin", False):
            unread = AdminNotification.query.filter_by(is_read=False).count()
        return dict(admin_unread_notifications=unread)

    @app.context_processor
    def inject_user_medals():
        from .public_cache import USER_MEDALS_TTL, get_or_compute

        def _compute_medals():
            from .models import User, Joke, Vote
            from sqlalchemy import func

            medals = {}
            now = datetime.utcnow()
            day_ago = now - timedelta(days=1)
            week_ago = now - timedelta(days=7)
            medal_icon = {1: "🥇", 2: "🥈", 3: "🥉"}
            place_label = {1: "Winner", 2: "Runner-up", 3: "3rd place"}

            def add_medals(rows, period_key, period_label):
                for rank, (user_id, _) in enumerate(rows, start=1):
                    icon = medal_icon.get(rank)
                    if not icon:
                        continue
                    tooltip = f"{period_label} – {place_label[rank]}"
                    medals.setdefault(user_id, {})[period_key] = {
                        "icon": icon,
                        "tooltip": tooltip,
                        "rank": rank,
                    }

            all_time_rows = (
                User.query.order_by(User.reputation.desc())
                .with_entities(User.id, User.reputation)
                .limit(3)
                .all()
            )
            add_medals(all_time_rows, "all_time", "All-Time")
            week_rows = (
                User.query.join(Joke, Joke.user_id == User.id)
                .join(Vote, Vote.joke_id == Joke.id)
                .filter(Vote.value > 0, Vote.created_at >= week_ago)
                .group_by(User.id)
                .order_by(func.sum(Vote.value).desc())
                .with_entities(User.id, func.sum(Vote.value))
                .limit(3)
                .all()
            )
            add_medals(week_rows, "week", "This Week")
            day_rows = (
                User.query.join(Joke, Joke.user_id == User.id)
                .join(Vote, Vote.joke_id == Joke.id)
                .filter(Vote.value > 0, Vote.created_at >= day_ago)
                .group_by(User.id)
                .order_by(func.sum(Vote.value).desc())
                .with_entities(User.id, func.sum(Vote.value))
                .limit(3)
                .all()
            )
            add_medals(day_rows, "today", "Today")
            return medals

        try:
            user_medals = get_or_compute(("user_medals",), USER_MEDALS_TTL, _compute_medals)
        except Exception:
            user_medals = {}
        return dict(user_medals=user_medals)

    @app.context_processor
    def inject_asset_bases():
        return dict(
            ASSET_BASE=app.config.get("ASSET_BASE", ""),
            CLIPS_URL=app.config.get("CLIPS_URL", ""),
            THUMBS_URL=app.config.get("THUMBS_URL", ""),
            UPLOADS_URL=app.config.get("UPLOADS_URL", ""),
            # kept for compatibility:
            MEDIA_BASE=app.config.get("MEDIA_BASE", ""),
            UPLOAD_BASE=app.config.get("UPLOAD_BASE", ""),
        )

    from .routes import main_bp
    from .auth import auth_bp
    from .forum import forum_bp
    from .admin import admin_bp
    from .games import games_bp

    from .politics import politics_bp, init_politics
    init_politics(app)
    app.register_blueprint(politics_bp)
    from .duplicate_finder import finder_bp
    app.register_blueprint(finder_bp)
    app.register_blueprint(main_bp)
    app.register_blueprint(auth_bp)
    app.register_blueprint(forum_bp, url_prefix="/forum")
    app.register_blueprint(admin_bp)
    app.register_blueprint(games_bp)
    from .push import push_bp
    app.register_blueprint(push_bp)
    from . import push_events  # Register transactional outbox listeners once.
    from .api_v1 import api_v1_bp
    app.register_blueprint(api_v1_bp)
    from . import sync_events  # Register Vxxxxxxxxx joke sync version listeners.

    @app.before_request
    def ensure_push_dispatcher():
        from .push_worker import start_dispatcher
        start_dispatcher(app)

    @app.context_processor
    def inject_push_config():
        return {"push_enabled_user": current_user.is_authenticated}

    @app.context_processor
    def inject_forum_unread_flag():
        from .models import ForumThread

        unread = False
        if current_user.is_authenticated:
            last_seen = getattr(current_user, "forum_last_seen_at", None)
            latest = (
                ForumThread.query.order_by(ForumThread.last_activity_at.desc())
                .with_entities(ForumThread.last_activity_at)
                .first()
            )
            if latest and latest[0]:
                if last_seen is None or latest[0] > last_seen:
                    unread = True
        return dict(forum_has_unread=unread)

    @app.context_processor
    def inject_unseen_joke_comments_flag():
        """Green glow on username menu when others commented on your posts."""
        has_unseen = False
        if current_user.is_authenticated:
            try:
                from .comment_reads import user_has_unseen_comments

                has_unseen = user_has_unseen_comments(current_user.id)
            except Exception:
                has_unseen = False
        return dict(has_unseen_joke_comments=has_unseen)

    @app.context_processor
    def inject_unseen_followed_comments_flag():
        """Cyan glow when followed jokes have new comments."""
        has_unseen = False
        if current_user.is_authenticated:
            try:
                from .follows import user_has_unseen_followed_comments

                has_unseen = user_has_unseen_followed_comments(current_user.id)
            except Exception:
                has_unseen = False
        return dict(has_unseen_followed_comments=has_unseen)

    from .joke_formatting import render_joke_body
    app.jinja_env.filters["joke_body"] = render_joke_body

    from .user_display import register_user_display
    register_user_display(app)

    from .page_views import register_page_view_shutdown
    register_page_view_shutdown(app)

    @app.before_request
    def record_user_activity():
        if not request.endpoint or request.endpoint == "static" or not current_user.is_authenticated:
            return
        now = datetime.utcnow()
        minute = now.replace(second=0, microsecond=0)
        if current_user.last_activity_at and current_user.last_activity_at >= minute:
            return
        # Conditional update keeps concurrent requests from moving activity backwards.
        from .models import User
        from sqlalchemy import or_
        from sqlalchemy.exc import OperationalError
        try:
            User.query.filter(
                User.id == current_user.id,
                or_(User.last_activity_at.is_(None), User.last_activity_at < minute),
            ).update({User.last_activity_at: now}, synchronize_session="fetch")
            db.session.commit()
        except OperationalError:
            db.session.rollback()

    # Ban logic
    @app.before_request
    def block_banned_users():
        if not current_user.is_authenticated:
            return
        if not hasattr(current_user, "is_banned"):
            return
        if not current_user.is_banned():
            return
        ep = request.endpoint or ""

        if ep == "static":
            return
        if ep.startswith("admin."):
            return
        if ep == "politics.party":
            return
        if ep.startswith("auth.") or ep.startswith("push.") or ep.startswith("api_v1."):
            return
        if request.method in ("POST", "PUT", "DELETE", "PATCH"):
            flash(f"Your account is banned until {current_user.ban_until}.", "danger")
            return redirect(url_for("main.index"))
        return

    from .html_compression import compress_public_html
    app.after_request(compress_public_html)

    return app


# Gunicorn imports `app` from this module
app = create_app()
