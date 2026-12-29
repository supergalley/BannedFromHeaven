# BannedFromHeaven (BFH) — System Architecture & Developer Guide

> **Quick AI Context Reference**: Dense architectural reference for BannedFromHeaven. Read this document first to navigate the codebase and avoid loading unnecessary files.

---

## 1. High-Level Overview

**BannedFromHeaven** is a high-traffic comedy community platform (Sickipedia style) featuring text jokes, image memes, and short video clips with voting, threaded comments, emoji reactions, user reputation, moderation queues, duplicate detection, user-to-user messaging, discussion forums, and administration tools.

```
                         [ Cloudflare / Internet ]
                                    │
                                    ▼
                         [ Traefik Reverse Proxy ]
              (HTTPS, SSL Certs, Canonical 301 Domain Redirects)
                   │                        │                 │
     ┌─────────────┴────────────┐           │                 │
     ▼                          ▼           ▼                 ▼
[ bannedfromheaven ]     [ bfh_nginx ]   [ bfh_tusd ]   [ sqlite-web ]
Port 8000 (Gunicorn)     Port 8080       Port 8080      Port 8080 (Admin UI)
Flask Core Web App       Media Delivery  Resumable      jokesdb.bannedfromheaven.com
                         /uploads/       Uploads
                         /clips/            │
                         /clip_thumbs/      ▼
                                    [ bfh_processor ]
                                    Port 8080 (Internal)
                                    Upload Hook & Transcoder
                                    (ffmpeg, Pillow, /hooks/tusd)
```

The logged-in **Games** page (`/games`) contains Hammer-Time, Fappy Turd, Spunk Invaders, and
Hell Serpent, with separate personal bests and top-ten leaderboards. `ArcadeRun`
records server-seeded rounds; `ArcadeBestScore` stores one best per player, game,
and rules version. See [the arcade source and scoring notes](app/static/arcade/README.md).
The original game engines and canvas artwork are MIT-licensed; this does not change
the license of unrelated website code.

---

## 2. Docker & Network Architecture

The stack runs via Docker Compose (`docker-compose.yaml`) across two external Docker bridge networks (`traefik` and `bannedfromheaven`):

| Container Name | Base Image / Build | Internal IP | External Routing (Traefik / Nginx) | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| `bannedfromheaven` | `python:3.12-slim` (Gunicorn 2w/4t) | `192.168.4.2` / `192.168.2.36` | `bannedfromheaven.com` (port 8000) | Main Flask web application, routing, auth, templates, API |
| `bannedfromheaven_nginx` | `nginx:alpine` | `192.168.2.38` | `media.bannedfromheaven.com` (port 8080) | High-performance static media delivery (`/uploads/`, `/clips/`, `/clip_thumbs/`) with immutable caching |
| `bannedfromheaven_tusd` | `tusproject/tusd:latest` | `192.168.4.3` / `192.168.2.39` | `${UPLOAD_DOMAIN}` (port 8080) | Resumable chunked file upload server (TUS protocol, 1GB max limit) |
| `bannedfromheaven_processor` | `bannedfromheaven:latest` | `192.168.4.4` | Internal only (port 8080) | Background webhook consumer (`app.upload_worker`); processes raw TUSD files via ffmpeg & Pillow, then finalizes via Flask API |
| `bannedfromheaven_db` | `coleifer/sqlite-web` | `192.168.2.40` | `jokesdb.bannedfromheaven.com` / `jokesdb.supergalley.com` | Protected SQLite web viewer interface |

### Domain & Redirect Rules
- **Canonical Apex**: `https://bannedfromheaven.com`
- **Permanent 301 Redirects**: Both Traefik and Flask `before_request` enforce 301 redirects for:
  - `www.bannedfromheaven.com/*` -> `https://bannedfromheaven.com/*`
  - `jokes.supergalley.com/*` -> `https://bannedfromheaven.com/*`
  - HTTP -> HTTPS

---

## 3. Directory & File Structure

```
/home/supergalley/docker/BannedFromHeaven/
├── Dockerfile                   # Python 3.12, ffmpeg, Gunicorn production container
├── docker-compose.yaml          # Multi-container orchestration (Flask, Nginx, TUSD, Worker, DB Web)
├── requirements.txt             # Python dependencies (Flask, SQLAlchemy, Login, Pillow, Bleach, etc.)
├── wsgi.py                      # WSGI entrypoint for Gunicorn (`wsgi:app`)
├── seed_subcategories.py        # One-shot database seeder for category topics
├── banning.log                  # Persistent audit log for admin user bans and IP wipes
│
├── nginx/
│   └── nginx.conf               # Media caching & byte-range streaming config
│
├── data/                        # Persistent shared volume
│   ├── jokes.db                 # SQLite primary database
│   ├── jokes.mbed               # Binary L2-normalized float32 vector index for embeddings
│   ├── embed_outbox/            # Durable file queue for remote X4 text embedding worker
│   ├── uploads/                 # Processed meme images (served by Nginx)
│   ├── clips/                   # Transcoded MP4 video clips (served by Nginx)
│   ├── clip_thumbs/             # Extracted video thumbnail JPGs (served by Nginx)
│   └── tusd/                    # Temporary in-flight TUS chunks
│
└── app/
    ├── __init__.py              # Application factory (`create_app`), DB init, context processors, SEO, 301s
    ├── models.py                # Complete SQLAlchemy data models (50+ fields & relations)
    ├── routes.py                # Main Blueprint: joke browsing, submission, search, voting, comments, moderation
    ├── auth.py                  # Auth Blueprint: login, registration, email verify holding pen, Cloudflare Turnstile
    ├── admin.py                 # Admin Blueprint: dashboard, user management, banning, category editor, settings
    ├── forum.py                 # Forum Blueprint: threads, nested quotes, emoji reactions, read states
    ├── games.py                 # Logged-in arcade, server-seeded rounds, replay-verified personal bests
    ├── arcade/rules.py          # Deterministic game simulation mirrored by static/arcade/core.js
    ├── duplicates.py            # De-duplication logic, soft-archiving, restore, appeals, audit logging
    ├── similarity.py            # Fast fuzzy matching (SequenceMatcher) & remote embedding lookup
    ├── mbed_index.py            # Pure-Python binary `.mbed` vector index parser & similarity search
    ├── embed_outbox.py          # File queue writer for async background embedding sync
    ├── upload_worker.py         # Webhook server for TUSD post-finish events & media pipeline
    ├── security.py              # IP detection (Cloudflare/Proxy headers), IP blocking, brute-force rate limits
    ├── banning.py               # Blacklist checks (email, IP, username) & ban audit logs
    ├── comment_reads.py         # Unseen comment tracking & green glow badges
    ├── follows.py               # Post follow tracking & cyan glow badges
    ├── mailer.py                # SMTP client for local postfix mailserver (`mail.supergalley.com:25`)
    ├── static/                  # CSS, JS, site logos, sprites, PWA manifest, seasonal assets
    └── templates/               # Jinja2 HTML templates
```

---

## 4. Database Schema Summary (`app/models.py`)

All models inherit from Flask-SQLAlchemy `db.Model` stored in `/data/jokes.db`.

```mermaid
erDiagram
    User ||--o{ Joke : creates
    User ||--o{ Comment : writes
    User ||--o{ Vote : casts
    User ||--o| UserProfile : has
    User ||--o{ Message : sends_receives
    User ||--o{ ForumThread : posts
    Category ||--o{ Subcategory : contains
    Category ||--o{ Joke : categorizes
    Subcategory ||--o{ Joke : subcategorizes
    Joke ||--o{ Comment : has
    Joke ||--o{ Vote : receives
    Joke ||--o{ JokeCommentReaction : has
    Joke ||--o{ JokeFollow : followed_by
    JokeDupePair ||--|| Joke : compares
    ArchivedJoke ||--o{ ArchivedVote : archives
    ArchivedJoke ||--o{ ArchivedComment : archives
    ArchivedJoke ||--o{ DuplicateAppeal : appeals
```

### Core Entities
1. **`User` / `UserProfile`**: Auth, password hashes (`generate_password_hash`), reputation score, ban status (`ban_until`), moderator/admin flags, appeal permission flags (`duplicate_appeals_banned`).
2. **`PendingRegistration`**: Holding pen for signups. Holds username, email, password hash, 6-digit code, and secret token. User row is **only** created after email verification.
3. **`BlacklistEntry` / `LoginAudit` / `LoginEvent`**: Global bans (IP, email, username) and detailed authentication tracking.
4. **`Category` / `Subcategory` / `CategoryModSuggestion`**: 2-level taxonomy. Moderators can propose additions/removals for admin approval.
5. **`Joke`**: Core post model:
   - Types: Text (`is_meme=False, is_clip=False`), Meme (`is_meme=True`, `image_filename`), Clip (`is_clip=True`, `video_filename`, `video_thumb`, `video_duration`, `video_size`).
   - Moderation: `review_status` (`approved`, `pending`, `rejected`), `is_quarantined`, `quarantine_locked`, `reject_reasons`.
   - Engagement: `score` (computed from votes), `salute_to` (attribution username).
6. **`JokeDraft`**: Auto-saved/editable drafts per user before publishing.
7. **`Vote`**: `value` (+1 standard upvote, +2 double-upvote, -1 downvote). Affects `joke.score` and author's `user.reputation`.
8. **`Comment` / `JokeCommentReaction`**: Threaded comments with quote support (`quoted_comment_id`) and 7 emoji reaction types (`like`, `love`, `care`, `haha`, `wow`, `sad`, `angry`).
9. **`JokeCommentRead` & `JokeFollow`**: Glow notification engine. Green glow for author unseen comments; cyan glow for followed posts.
10. **`Message` & `MessageBlock`**: Direct message inbox/outbox between users with blocking.
11. **`ForumThread`, `ForumReply`, `ForumReaction`, `ForumThreadRead`**: Complete forum boards with unread indicator logic.
12. **`SiteSettings`**: Runtime singleton for rate limits (max jokes/hr, max jokes/day), pinned banner, announcements marquee (JSON items & theme), and seasonal snow/fireworks toggles.

### De-duplication & Soft-Archive Entities
- **`JokeDupePair`**: Records candidate pairs (`joke_older_id`, `joke_newer_id`, `score`, `method`, `status`: `pending`, `resolved_delete_newer`, `not_dupe`).
- **`ArchivedJoke`, `ArchivedVote`, `ArchivedComment`, `ArchivedCommentReaction`**: When a joke is marked as a duplicate, it is removed from `jokes` and moved to `archived_jokes`. Author reputation is reversed, votes and comments are saved.
- **`DuplicateAppeal`**: Allows authors of archived duplicates to appeal to admins. Restoring moves all rows back into live tables and restores reputation.
- **`DupeModerationLog`**: Audit trail of all moderator de-duplication actions.

---

## 5. Core Subsystems & Workflows

### A. Joke Submission & Resumable Media Flow
1. **Text Jokes**:
   - Submitted via standard POST to `/submit`.
   - Evaluated against `hard_block_recent_duplicate()` (blocks identical re-submits in <48h).
   - Evaluated against `find_similar_jokes()` (combines `difflib.SequenceMatcher` + unit-vector cosine search in `jokes.mbed`).
   - If potential match found, prompts user on `submit_similar.html` before final commit.
   - Enqueues new joke to `embed_outbox.py` for background vector indexing.
2. **Memes & Video Clips**:
   - Client-side uses TUSD resumable protocol to `${UPLOAD_DOMAIN}`.
   - `bannedfromheaven_tusd` writes chunks to `/data/tusd/`.
   - On completion, TUSD sends webhook to `bannedfromheaven_processor` (`/hooks/tusd`).
   - Processor executes `process_meme_image` (Pillow optimization) or `process_clip_video` (ffmpeg MP4 transcoding + thumbnail extraction).
   - Processor calls `/api/uploads/finalize` on Flask using `UPLOADS_SHARED_SECRET`.

### B. Similarity & Vector Indexing (`.mbed` Format)
- **Binary Format (`app/mbed_index.py`)**: Custom pure-Python L2-normalized float32 index:
  - Header: Magic `BFMB` (4B), Version `1` (u32), Count `N` (u32), Dimension `D` (u32), Model Name (string), Timestamp (u64).
  - Data: `N` IDs (u32) + `N * D` floats (f32).
  - Search: Cosine similarity is computed via dot product in linear time without NumPy.
- **Remote Embed Proxy**: `similarity.remote_embed()` calls `BFH_EMBED_PROXY_URL` (Ollama on remote host/X4 node) to embed incoming joke queries.

### C. Moderation & Quarantine System
- **Quarantine**: Moderators can quarantine offensive/illegal/spam jokes with structured tags (`QUARANTINE_REASONS`: `Copied`, `Legally dangerous`, `Not a joke`, `Personal attack`, `Unfunny Bandwagon`, `Wasp-esque`).
- **Duplicate Review Queue**: `/moderation/duplicates` presents side-by-side comparisons of flagged pairs with confidence filters (`≥90% High`, `≥75% Medium`).

### D. Security & Anti-Abuse
- **Client IP Extraction**: `security.get_client_ip()` checks `CF-Connecting-IP` -> `True-Client-IP` -> `X-Forwarded-For` -> `remote_addr`.
- **Brute-Force Rate Limiting**: `security.too_many_failed_logins()` checks `LoginAudit` for failures within 10 minutes (limit: 8).
- **Turnstile Captcha**: Cloudflare verification on register and password reset.

---

## 6. Key Configuration & Environment Variables

| Variable | Default / Container Path | Description |
| :--- | :--- | :--- |
| `DOMAIN` | `bannedfromheaven.com` | Primary canonical domain |
| `CANONICAL_HOST` | `bannedfromheaven.com` | Hostname for 301 redirects |
| `MEDIA_DOMAIN` / `MEDIA_BASE` | `media.bannedfromheaven.com` | Public CDN/Nginx base for images and clips |
| `UPLOAD_DOMAIN` | `upload.bannedfromheaven.com` | TUSD endpoint for uploads |
| `UPLOADS_SHARED_SECRET` | Secret string | Token for processor-to-Flask internal API |
| `BFH_EMBED_PROXY_URL` | `http://192.168.4.1:18765/embed` | HTTP proxy to Ollama on host/X4 node |
| `BFH_MBED_PATH` | `/data/jokes.mbed` | Path to text embeddings index file |
| `BFH_EMBED_OUTBOX` | `/data/embed_outbox` | Directory queue for outgoing text embeddings |
| `MAIL_SMTP_HOST` | `mail.supergalley.com` | Internal Postfix SMTP server |
| `MAIL_SMTP_PORT` | `25` | SMTP port |
| `TURNSTILE_SITE_KEY` | Env key | Cloudflare Turnstile public key |
| `TURNSTILE_SECRET_KEY`| Env key | Cloudflare Turnstile private key |
| `BANNING_LOG_PATH` | `/data/banning.log` | Path for disk-based user ban dump |

---

## 7. Developer Utility Scripts

- **`./xanderMake`**: Builds production image `bannedfromheaven:latest`.
- **`./ClearUsersPassword <username>`**: Resets a user's password directly in `jokes.db` to `ChangeMe123`.
- **`./addjoketype <slug> <name>`**: Adds a new top-level category directly via docker exec.
- **`python seed_subcategories.py`**: Seeds the database with curated subcategory tags across all existing categories.

The submit/edit joke toolbar uses locally hosted Quill 2.0.3 (BSD licence in
`app/static/vendor/quill/LICENSE`). `jokes.body` and `joke_drafts.body` remain
plain text; optional `body_format` columns hold validated text inserts and only
bold, italic and strikethrough flags. Rendering escapes the text and generates
only those inline tags. Search, duplicate detection, previews and copy buttons
continue using plain text. If the editor fails to load, the textarea remains usable.

Rollback: reverting the formatting commit requires no database downgrade. The
previous code ignores the extra nullable columns and displays the plain-text body.
Keep those columns when rolling back so formatting can return after redeployment.

Web Push notifications are opt-in per device at `/notifications` (account menu). Alerts open the relevant conversation,
joke, or the recipient’s private profile account-status section.
They cover inbox messages, new warning strikes/bans, and a joke's first score of
10 or more. `PushEvent` records milestones permanently, so score bounces do not
repeat them. Existing achievements are baselined on startup without sending alerts.
`PushDelivery` targets devices subscribed at event time, commits alongside the
original action, and is delivered by background threads in the web workers using
short database leases. Temporary failures retry up to five times; expired device
subscriptions are removed. No external notification vendor/account is required.
VAPID signing keys are generated once in `push_identity` and survive restarts;
treat database backups as sensitive and do not publish those keys or subscriptions.
The image includes `pywebpush`; rebuild it when updating `requirements.txt`.

The service worker is served at `/push-sw.js` with root scope. It handles alerts,
clicks and app badges only; it never caches pages or intercepts browsing. Notification
previews omit message contents and private moderation reasons. App icon badges
count unread inbox messages and refresh on app opening, while visible, or with the
next visible alert. iOS forbids silent badge-only push updates, so another device's
badge may lag after messages are read elsewhere. Home Screen installation and
explicit permission are required on iOS 16.4+. Signing out disconnects the current
device. Reverting the code leaves only additional tables; old code
continues to run and the inactive service worker does not affect page requests.

Notification links include Safari's native `navigate` destination and the legacy
URL fields. The click handler foregrounds an existing app first, asks the page to
route directly, and falls back to native navigation/opening a new window. A clicked
destination is kept in device-local IndexedDB for at most five minutes, then
acknowledged and cleared on arrival. The shared page bootstrap recovers it after
a cold start at the homepage or a sign-in redirect; it does not cache page content.
Run `node tests/check_push_sw.cjs` for background/cold-start, failed-client, native
link and destination-validation regressions.

## Public HTML compression and CSRF masking

The site-wide session CSRF secret stays unchanged, but templates receive a fresh
`m1.` masked token on every render. Form, JSON and AJAX validation accepts these
masks and legacy raw tokens, so existing tabs remain usable. Masking does not
replace validation. Recovery, arcade and push tokens keep their existing dedicated
validators; those pages and endpoints are excluded from this HTML compression.

`app/html_compression.py` enables gzip for successful, non-streaming GET/HEAD HTML
from the jokes/memes/clips feeds, search, and approved public joke details. Auth-only,
pending and quarantined joke details do not qualify. Account, inbox, authentication,
admin, moderation, games, API, static and media routes are excluded. Small responses,
already encoded content and `no-transform` responses are left alone. Gzip includes
random-length header padding; masks provide the primary protection for the site-wide
CSRF token. Responses preserve `Vary: Cookie`, add `Accept-Encoding`, are marked
private, and discard identity-byte validators when encoded. No shared page cache is
introduced. Traefik needs no compression middleware and skips already encoded
responses if one is added later.

Compression defaults on. To turn it off without invalidating masked tokens, set
`BFH_HTML_COMPRESSION=false` in the deployment's ignored `.env` and recreate only
the web service with `docker compose up -d --no-deps bannedfromheaven`. Keep the
mask decoder installed; do not roll back CSRF validation just to disable gzip.
The configured masking-off fallback also disables HTML compression automatically.
No database migration or session reset is needed.

Run `tests/test_html_compression.py` with a disposable `/tmp/` database for token,
policy and application integration tests. `python3 tests/check_html_compression.py`
is an opt-in host-side test: it uses an in-memory database snapshot and a temporary
Traefik process on unpublished private ports, without changing production routing.
Its HTTPS fixture uses a temporary default certificate; production TLS is unchanged.

## Politics section

`/politics/` is an independent content namespace implemented by `app/politics.py`
and `app/templates/politics/`. It shares login, account restrictions and staff
roles. It does not use normal Joke, Vote or Comment tables, embedding files,
duplicate queues, normal reputation, normal feed preferences or notifications.
There is no automatic content migration or username-specific filtering. Moderators
can explicitly move individual normal-site posts using `>Politics` or the
De-Politicise tools in Mod Room.

Production mounts `./politics:/politics`, configured by `POLITICS_ROOT`. Its
`politics.db`, uploads, clips, thumbnails and processing temporary files all live
there. Only permission-checked `/politics/media/...` routes expose media; the DB
and temporary files are never served. Political data is ignored by Git and image
builds. Back up this directory along with the main account DB.

The main `users` table receives an additive, default-zero `PoliticsReputation`
column (ORM attribute `politics_reputation`). Each non-self up/down vote changes
that score by +1/-1. Repeated vote requests are idempotent. Removing a post or
returning an edited post to review reverses its political contribution;
approval/restoration reapplies it. Political voting leaves `reputation` untouched.
An explicit moderator move subtracts the original vote sum from normal reputation
and adds it to political reputation. SQLite ATTACH
transactions commit vote, post score and account score together. Author/voter
creation timestamps prevent a reused numeric user ID inheriting old content.

New accounts requiring moderation enter `/politics/review`, restricted to
moderators/admins. Staff can approve, reject or remove posts and remove comments.
Authors can edit/remove their own posts/comments. Posts are soft-removed, with
media access restricted to their author and staff. Search, date/sort filters and
pagination are included. The current username and political score appear at the
top; Politics has no separate reputation leaderboard. Submissions accept plain
text, safely processed images, and clips through the existing validated encoder.
Political posts have an independent quota of 20/day (staff exempt); comments are
limited to five/minute. Political clips process synchronously at low priority;
normal resumable upload/embedding workers are not involved.

Deployment: back up `data/jokes.db`; create the `politics` mount directory; then
recreate only the web service with the updated compose. No image rebuild or new
dependency is needed. The X4 Arcane web service needs its own corresponding mount
from the mirrored Politics directory and `POLITICS_ROOT=/politics`. Install
`ops/bfh_live_mirror.sh` as `~/bin/bfh_live_mirror.sh` and restart the user mirror
service: it excludes live SQLite files from ordinary rsync and backs up the two
DBs from one read snapshot. `--inplace` preserves mounted database inodes on X4;
keep fallback writes disabled while the primary is authoritative. This is a backup,
not an active/active database replication protocol.

Rollback: revert application/configuration changes and recreate the web service.
Keep the Politics directory and additive users column so data survives a later
redeployment. Do not drop that column or restore an older main DB just to hide the
section. Explicit moderator moves are committed data changes and are not undone
by reverting code. Their source snapshots, voting history and moderator identity
are retained in `politics.db` (`transfers`) for audit and operator recovery.

Tests require disposable locations for both `jokeDB=/tmp/...db` and
`POLITICS_ROOT=/tmp/...`; never point the test suite at production.

Political party choice is stored in `users.PoliticsParty` (ORM `politics_party`).
`users.PoliticsCountry` (ORM `politics_country`) defaults to UK. Signed-in users
choose a UK affiliation (Reform, Restore, Tories, Labour, Greens or LibDems),
a USA affiliation (Republican/red or Democrat/blue), or No Affiliation/white
before entering Politics. Country and affiliation are validated and saved
together. Existing UK choices survive the additive country-column migration. The selection screen explains its public colour use.
Politics usernames reuse main-site medals; no political votes feed medal queries.
The joined mode selector uses the normal feed control styling.

`/politics/staff/depoliticise` lists a chosen user's main-site posts, twenty full
cards at a time; `/politics/staff/users` powers the search, with
`manchestermattress` first in the unfiltered suggestions. Both require staff.
Moves require staff, CSRF and the source creation timestamp. One attached SQLite
transaction transfers the post, signed vote values (including self +1 and +2
supervotes), comments/quotes/reactions, reputation and an audit snapshot, and
removes the main rows/dependent records. Source media is copied before the write
transaction; a failure rolls back scores/content and removes new copies. Original
files are deleted after commit only if unreferenced. Quarantined posts cannot be
moved, private posts stay private, and original date/formatting are retained.
A unique source-ID/timestamp pair makes retries safe even when main IDs are
reused. Native sync gets a delete event; embedding deletion is queued after
commit. Cleanup failures are tracked and retried by repeated moves or staff review
access. Old main detail links redirect to the Politics post when the main ID is
no longer active. Existing milestone notification links are retargeted.

Staff review uses an ID cursor rather than OFFSET, so moving posts while paging
cannot skip unreviewed posts. If rolling back after private main-site posts have
been moved, retain the `auth_only` checks or temporarily hide Politics at the
proxy; the original initial Politics implementation predates private transfers.

## Weekly downvote username badge

Main-site `votes.LatestVoteTime` is backfilled from `created_at` on migration.
New votes initialise both timestamps; ORM changes to `value` update only the
latest timestamp, covering web/API votes. The original timestamp remains intact.
The shared username renderer and dynamic profile links show DownvoteWanker.webp
when non-self votes in the last seven days have D > 2 and 8D > 5U. Positive votes
count as one each, including +2 votes. Politics votes are excluded. The aggregate
uses an index on `(LatestVoteTime,user_id)` and a 60-second per-worker cache;
subsequent renders automatically remove badges when users cease to qualify.
Tooltip: `Last 7 days: ↓D ↑U`. Existing open pages retain their rendered snapshot.
Rolling back the feature can leave the additive column/index in place.
