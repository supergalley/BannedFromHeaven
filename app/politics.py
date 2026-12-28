"""Isolated Politics content. Only accounts and PoliticsReputation are shared.

A separate SQLite database is attached to the account database for atomic score
updates. Normal political posting never uses main Joke/Vote/Comment, duplicate or
embedding paths. Explicit staff transfers move existing content atomically and
retire its main-site records. Media destinations never use global overrides.
"""
import os
import json
import shutil
import sqlite3
import tempfile
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

from flask import Blueprint, abort, current_app, flash, jsonify, redirect, render_template, request, send_from_directory, url_for
from flask_login import current_user, login_required

from . import db

politics_bp = Blueprint('politics', __name__, url_prefix='/politics')
SCHEMA = '''
CREATE TABLE IF NOT EXISTS posts (
 id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, user_created_at TEXT,
 kind TEXT NOT NULL CHECK(kind IN ('jokes','memes','clips')), body TEXT NOT NULL,
 body_format TEXT, auth_only INTEGER NOT NULL DEFAULT 0,
 created_at TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('approved','pending','removed')),
 score INTEGER NOT NULL DEFAULT 0, image TEXT, video TEXT, thumb TEXT);
CREATE INDEX IF NOT EXISTS politics_feed_new ON posts(status,kind,created_at DESC,id DESC);
CREATE INDEX IF NOT EXISTS politics_feed_best ON posts(status,kind,score DESC,id DESC);
CREATE INDEX IF NOT EXISTS politics_author ON posts(user_id,user_created_at,created_at);
CREATE TABLE IF NOT EXISTS votes (
 post_id INTEGER NOT NULL REFERENCES posts(id), user_id INTEGER NOT NULL,
 user_created_at TEXT NOT NULL, value INTEGER NOT NULL CHECK(value IN (-1,1,2)), created_at TEXT,
 PRIMARY KEY(post_id,user_id,user_created_at));
CREATE TABLE IF NOT EXISTS comments (
 id INTEGER PRIMARY KEY AUTOINCREMENT, post_id INTEGER NOT NULL REFERENCES posts(id),
 user_id INTEGER NOT NULL, user_created_at TEXT, body TEXT NOT NULL, created_at TEXT NOT NULL,
 removed INTEGER NOT NULL DEFAULT 0, quoted_comment_id INTEGER);
CREATE INDEX IF NOT EXISTS politics_comments_post ON comments(post_id,created_at);
CREATE TABLE IF NOT EXISTS comment_reactions (
 id INTEGER PRIMARY KEY AUTOINCREMENT, comment_id INTEGER NOT NULL REFERENCES comments(id),
 user_id INTEGER NOT NULL, user_created_at TEXT, reaction_type TEXT NOT NULL, created_at TEXT);
CREATE TABLE IF NOT EXISTS transfers (
 post_id INTEGER PRIMARY KEY REFERENCES posts(id), source_id INTEGER NOT NULL,
 source_created_at TEXT NOT NULL, snapshot TEXT NOT NULL, moved_by INTEGER NOT NULL,
 moved_at TEXT NOT NULL, completed INTEGER NOT NULL DEFAULT 0,
 UNIQUE(source_id,source_created_at));
CREATE TABLE IF NOT EXISTS activity (
 id INTEGER PRIMARY KEY AUTOINCREMENT, post_id INTEGER NOT NULL, actor_id INTEGER NOT NULL,
 action TEXT NOT NULL, created_at TEXT NOT NULL);
'''


def init_politics(app):
    root = Path(os.environ.get('POLITICS_ROOT') or Path(app.root_path).parent / 'politics').resolve()
    app.config.setdefault('POLITICS_ROOT', str(root))
    for folder in ('uploads', 'clips', 'clip_thumbs', 'tmp'):
        (root / folder).mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(root / 'politics.db', timeout=10) as conn:
        conn.executescript(SCHEMA)
        migrate_politics(conn)


@contextmanager
def store(write=False):
    """Atomic cross-database changes; only explicit transfers change main reputation."""
    conn = sqlite3.connect(Path(current_app.config['POLITICS_ROOT']) / 'politics.db', timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('ATTACH DATABASE ? AS accounts', (str(db.engine.url.database),))
        if write:
            conn.execute('BEGIN IMMEDIATE')
        yield conn
        if write:
            conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def staff():
    return current_user.is_authenticated and (current_user.is_admin or current_user.is_moderator)


def identity(conn):
    row = conn.execute('SELECT created_at FROM accounts.users WHERE id=?', (current_user.id,)).fetchone()
    if row is None:
        abort(403)
    return row[0]


def owns(conn, post):
    return current_user.is_authenticated and post['user_id'] == current_user.id and post['user_created_at'] == identity(conn)


def can_view(conn, post):
    return (post['status'] == 'approved' and (not post['auth_only'] or current_user.is_authenticated)) or staff() or owns(conn, post)


def writable():
    if current_user.is_banned():
        abort(403)


def get_post(conn, post_id):
    post = conn.execute('SELECT p.*,u.username,u.PoliticsParty AS party,u.is_admin,u.is_moderator FROM posts p LEFT JOIN accounts.users u ON u.id=p.user_id AND u.created_at IS p.user_created_at WHERE p.id=?', (post_id,)).fetchone()
    if post is None or not can_view(conn, post):
        abort(404)
    result = dict(post)
    result['my_vote'] = 0
    if current_user.is_authenticated:
        vote = conn.execute('SELECT value FROM votes WHERE post_id=? AND user_id=? AND user_created_at=?', (post_id,current_user.id,identity(conn))).fetchone()
        result['my_vote'] = vote[0] if vote else 0
    return result


def adjust_rep(conn, post, delta):
    conn.execute('UPDATE accounts.users SET PoliticsReputation=COALESCE(PoliticsReputation,0)+? WHERE id=? AND created_at IS ?', (delta, post['user_id'], post['user_created_at']))


def change_status(conn, post, status):
    if post['status'] == status:
        return
    delta = post['score'] * ((1 if status == 'approved' else 0) - (1 if post['status'] == 'approved' else 0))
    if delta:
        adjust_rep(conn, post, delta)
    conn.execute('UPDATE posts SET status=? WHERE id=?', (status, post['id']))
    conn.execute('INSERT INTO activity(post_id,actor_id,action,created_at) VALUES(?,?,?,?)', (post['id'], current_user.id, status, datetime.utcnow().isoformat()))


@politics_bp.get('/')
@politics_bp.get('/<any(jokes,memes,clips):kind>')
def feed(kind='jokes'):
    page = max(1, min(request.args.get('page', 1, type=int) or 1, 10000))
    sort = 'best' if request.args.get('sort') == 'best' else 'newest'
    period = request.args.get('range', 'all')
    days = {'day': 1, 'week': 7, 'month': 30}.get(period)
    period = period if days else 'all'
    search = request.args.get('q', '').strip()[:200]
    where, args = 'p.status=? AND p.kind=?', ['approved', kind]
    if not current_user.is_authenticated:
        where += ' AND p.auth_only=0'
    if days:
        where += ' AND p.created_at>=?'
        args.append((datetime.utcnow()-timedelta(days=days)).isoformat())
    if search:
        where += " AND p.body LIKE ? ESCAPE '\\'"
        args.append('%'+search.replace('\\','\\\\').replace('%','\\%').replace('_','\\_')+'%')
    order = 'p.score DESC,p.id DESC' if sort == 'best' else 'p.id DESC'
    with store() as conn:
        posts = conn.execute(f'''SELECT p.*,u.username,u.PoliticsParty AS party,u.is_admin,u.is_moderator,
          (SELECT COUNT(*) FROM comments c WHERE c.post_id=p.id AND c.removed=0) comment_count
          FROM posts p LEFT JOIN accounts.users u ON u.id=p.user_id AND u.created_at IS p.user_created_at
          WHERE {where} ORDER BY {order} LIMIT 21 OFFSET ?''', args+[(page-1)*20]).fetchall()
        posts = [dict(post) for post in posts]
        if current_user.is_authenticated and posts:
            marks=','.join('?' for _ in posts)
            votes=dict(conn.execute(f'SELECT post_id,value FROM votes WHERE user_id=? AND user_created_at=? AND post_id IN ({marks})', [current_user.id,identity(conn)]+[post['id'] for post in posts]).fetchall())
            for post in posts:
                post['my_vote']=votes.get(post['id'],0)
        pending = conn.execute("SELECT COUNT(*) FROM posts WHERE status='pending'").fetchone()[0] if staff() else 0
    return render_template('politics/feed.html', posts=posts[:20], more=len(posts)>20, page=page, kind=kind, sort=sort, period=period, search=search, pending=pending)


@politics_bp.route('/submit', methods=['GET', 'POST'])
@login_required
def submit():
    writable()
    if request.method == 'GET':
        return render_template('politics/form.html', post=None)
    kind = request.form.get('kind')
    body = request.form.get('body', '').strip()
    if kind not in ('jokes','memes','clips') or len(body)>10000 or (kind=='jokes' and not body) or len(body)>500 and kind!='jokes':
        abort(400, 'Choose a post type and enter a valid joke or caption (10,000 / 500 characters).')
    # Isolated quota: political submissions do not consume normal posting limits.
    with store() as conn:
        born = identity(conn)
        count = conn.execute('SELECT COUNT(*) FROM posts WHERE user_id=? AND user_created_at IS ? AND created_at>=?', (current_user.id,born,(datetime.utcnow()-timedelta(days=1)).isoformat())).fetchone()[0]
        if count >= 20 and not staff():
            abort(429, 'Politics limit: 20 posts per day.')
    media = {'image':None, 'video':None, 'thumb':None}
    root = Path(current_app.config['POLITICS_ROOT'])
    saved = []
    try:
        if kind != 'jokes':
            # Processing completes before acquiring a database write lock.
            from .routes import process_meme_image, process_clip_video
            from contextlib import ExitStack
            from werkzeug.datastructures import FileStorage
            with ExitStack() as resources, tempfile.TemporaryDirectory(dir=root/'tmp') as temporary:
                uploaded=request.files.get('media')
                if not uploaded or not uploaded.filename:
                    from .models import JokeDraft
                    draft_id=request.form.get('draft_id',type=int)
                    draft=db.session.get(JokeDraft,draft_id) if draft_id else None
                    if draft and draft.user_id==current_user.id:
                        filename=draft.image_filename if kind=='memes' else draft.video_filename
                        folder=current_app.config['UPLOAD_FOLDER' if kind=='memes' else 'CLIPS_FOLDER']
                        if filename and Path(filename).name==filename:
                            uploaded=FileStorage(stream=resources.enter_context(open(Path(folder)/filename,'rb')),filename=filename)

                if kind == 'memes':
                    media['image'] = process_meme_image(uploaded, upload_folder=temporary)
                else:
                    media['video'], media['thumb'], _, _ = process_clip_video(uploaded, clips_folder=temporary, thumbs_folder=temporary, temp_folder=temporary)
                for key, folder in (('image','uploads'),('video','clips'),('thumb','clip_thumbs')):
                    if media[key]:
                        source = Path(temporary)/media[key]
                        media[key] = uuid.uuid4().hex+source.suffix
                        target = root/folder/media[key]
                        source.replace(target)
                        saved.append(target)
        with store(write=True) as conn:
            born = identity(conn)
            # Recheck inside transaction to prevent simultaneous quota bypass.
            count = conn.execute('SELECT COUNT(*) FROM posts WHERE user_id=? AND user_created_at IS ? AND created_at>=?', (current_user.id,born,(datetime.utcnow()-timedelta(days=1)).isoformat())).fetchone()[0]
            if count>=20 and not staff(): abort(429)
            status = 'pending' if current_user.needs_moderator and not staff() else 'approved'
            cur = conn.execute('INSERT INTO posts(user_id,user_created_at,kind,body,created_at,status,image,video,thumb) VALUES(?,?,?,?,?,?,?,?,?)', (current_user.id,born,kind,body,datetime.utcnow().isoformat(),status,media['image'],media['video'],media['thumb']))
            post_id = cur.lastrowid
    except BaseException as error:
        for target in saved:
            target.unlink(missing_ok=True)
        if isinstance(error, ValueError):
            flash(str(error), 'danger')
            return render_template('politics/form.html', post=None), 400
        raise
    if status == 'pending':
        flash('Submitted to the Politics review queue.', 'info')
    return redirect(url_for('politics.detail', post_id=post_id))


@politics_bp.get('/post/<int:post_id>')
def detail(post_id):
    with store() as conn:
        post = get_post(conn,post_id)
        comments = conn.execute('SELECT c.*,u.username,u.PoliticsParty AS party,u.is_admin,u.is_moderator FROM comments c LEFT JOIN accounts.users u ON u.id=c.user_id AND u.created_at IS c.user_created_at WHERE c.post_id=? AND c.removed=0 ORDER BY c.id LIMIT 500', (post_id,)).fetchall()
        comments=[dict(comment) for comment in comments]
        by_id={comment['id']:comment for comment in comments}
        reactions=conn.execute('SELECT r.comment_id,r.reaction_type,COUNT(*) count FROM comment_reactions r JOIN comments c ON c.id=r.comment_id WHERE c.post_id=? GROUP BY r.comment_id,r.reaction_type',(post_id,)).fetchall()
        for comment in comments:
            comment['quoted']=by_id.get(comment['quoted_comment_id'])
            comment['reaction_counts']=[r for r in reactions if r['comment_id']==comment['id']]
        editable = staff() or owns(conn,post)
    return render_template('politics/detail.html', post=post, comments=comments, editable=editable)


@politics_bp.post('/post/<int:post_id>/vote')
@login_required
def vote(post_id):
    writable()
    payload = request.get_json(silent=True) or {}
    value = payload.get('value')
    if type(value) is not int or value not in (-1,0,1,2):
        abort(400)
    with store(write=True) as conn:
        post = get_post(conn,post_id)
        if post['status']!='approved' or owns(conn,post):
            abort(403)
        born = identity(conn)
        old = conn.execute('SELECT value FROM votes WHERE post_id=? AND user_id=? AND user_created_at=?', (post_id,current_user.id,born)).fetchone()
        old = old[0] if old else 0
        # Explicit desired state makes duplicate/retried requests idempotent.
        if value:
            conn.execute('INSERT INTO votes(post_id,user_id,user_created_at,value) VALUES(?,?,?,?) ON CONFLICT(post_id,user_id,user_created_at) DO UPDATE SET value=excluded.value', (post_id,current_user.id,born,value))
        else:
            conn.execute('DELETE FROM votes WHERE post_id=? AND user_id=? AND user_created_at=?', (post_id,current_user.id,born))
        delta = value-old
        conn.execute('UPDATE posts SET score=score+? WHERE id=?', (delta,post_id))
        adjust_rep(conn,post,delta)
        score = post['score']+delta
    return jsonify(score=score, value=value)


@politics_bp.post('/post/<int:post_id>/comment')
@login_required
def comment(post_id):
    writable()
    body = request.form.get('body','').strip()
    if not body or len(body)>3000: abort(400)
    with store(write=True) as conn:
        post = get_post(conn,post_id)
        if post['status']!='approved': abort(403)
        born = identity(conn)
        recent = conn.execute('SELECT COUNT(*) FROM comments WHERE user_id=? AND user_created_at IS ? AND created_at>=?', (current_user.id,born,(datetime.utcnow()-timedelta(minutes=1)).isoformat())).fetchone()[0]
        if recent>=5: abort(429)
        conn.execute('INSERT INTO comments(post_id,user_id,user_created_at,body,created_at) VALUES(?,?,?,?,?)', (post_id,current_user.id,born,body,datetime.utcnow().isoformat()))
    return redirect(url_for('politics.detail',post_id=post_id)+'#comments')


@politics_bp.post('/comment/<int:comment_id>/remove')
@login_required
def remove_comment(comment_id):
    writable()
    with store(write=True) as conn:
        row=conn.execute('SELECT * FROM comments WHERE id=?',(comment_id,)).fetchone()
        if row is None: abort(404)
        if not staff() and not (row['user_id']==current_user.id and row['user_created_at']==identity(conn)): abort(403)
        conn.execute('UPDATE comments SET removed=1 WHERE id=?',(comment_id,))
    return redirect(url_for('politics.detail',post_id=row['post_id']))


@politics_bp.route('/post/<int:post_id>/edit',methods=['GET','POST'])
@login_required
def edit(post_id):
    writable()
    with store(write=request.method=='POST') as conn:
        post=get_post(conn,post_id)
        if not staff() and not owns(conn,post): abort(403)
        if post['status']=='removed' and not staff(): abort(403)
        if request.method=='POST':
            body=request.form.get('body','').strip()
            if len(body)>(10000 if post['kind']=='jokes' else 500) or not body and post['kind']=='jokes': abort(400)
            conn.execute('UPDATE posts SET body=?,body_format=NULL WHERE id=?',(body,post_id))
            if current_user.needs_moderator and not staff(): change_status(conn,post,'pending')
            return redirect(url_for('politics.detail',post_id=post_id))
    return render_template('politics/form.html',post=post)


@politics_bp.post('/post/<int:post_id>/moderate')
@login_required
def moderate(post_id):
    writable()
    action=request.form.get('action')
    if action not in ('approved','removed'): abort(400)
    with store(write=True) as conn:
        post=get_post(conn,post_id)
        if not staff() and not (action=='removed' and owns(conn,post)): abort(403)
        if action=='approved' and not staff(): abort(403)
        change_status(conn,post,action)
    return redirect(url_for('politics.review' if staff() else 'politics.feed'))


@politics_bp.get('/review')
@login_required
def review():
    if not staff(): abort(403)
    with store() as conn:
        posts=conn.execute("SELECT p.*,u.username,u.PoliticsParty AS party,u.is_admin,u.is_moderator FROM posts p LEFT JOIN accounts.users u ON u.id=p.user_id AND u.created_at IS p.user_created_at WHERE p.status='pending' ORDER BY p.id LIMIT 20").fetchall()
    return render_template('politics/review.html',posts=posts)


@politics_bp.get('/media/<any(uploads,clips,clip_thumbs):folder>/<filename>')
def media(folder,filename):
    column={'uploads':'image','clips':'video','clip_thumbs':'thumb'}[folder]
    with store() as conn:
        post=conn.execute(f'SELECT * FROM posts WHERE {column}=?',(filename,)).fetchone()
        if post is None or not can_view(conn,post): abort(404)
        public=post['status']=='approved'
    response=send_from_directory(Path(current_app.config['POLITICS_ROOT'])/folder,filename,conditional=True,max_age=3600 if public else 0)
    # Shared caches cannot bypass moderation/permission changes.
    response.headers['Cache-Control']='private, no-cache'
    response.headers['X-Content-Type-Options']='nosniff'
    return response


PARTIES = {
    'Reform': ('Reform', 'reform'), 'Restore': ('Restore', 'restore'),
    'Tories': ('Tories', 'tories'), 'Labour': ('Labour', 'labour'),
    'Greens': ('Greens', 'greens'), 'LibDems': ('Lib Dems', 'libdems'),
    'Republican': ('Republican', 'republican'), 'Democrat': ('Democrat', 'democrat'),
    'NoAffiliation': ('Other/No Affiliation', 'none'),
    'USGreens': ('Greens', 'greens'), 'Libertarian': ('Libertarian', 'libertarian'),
}
COUNTRY_PARTIES = {
    'UK': ('Reform','Restore','Tories','Labour','Greens','LibDems','NoAffiliation'),
    'USA': ('Republican','Democrat','USGreens','Libertarian','NoAffiliation'),
}


def migrate_politics(conn):
    """Additive content migration, and retain imported main-site +2 votes."""
    conn.execute('BEGIN IMMEDIATE')
    try:
        for table, fields in {
            'posts': [('body_format','TEXT'),('auth_only','INTEGER NOT NULL DEFAULT 0')],
            'comments': [('quoted_comment_id','INTEGER')],
        }.items():
            columns={r[1] for r in conn.execute(f'PRAGMA table_info({table})')}
            for name, definition in fields:
                if name not in columns:
                    conn.execute(f'ALTER TABLE {table} ADD COLUMN {name} {definition}')
        columns={r[1] for r in conn.execute('PRAGMA table_info(votes)')}
        if 'created_at' not in columns:
            conn.execute('ALTER TABLE votes RENAME TO votes_previous')
            conn.execute('''CREATE TABLE votes (
                post_id INTEGER NOT NULL REFERENCES posts(id), user_id INTEGER NOT NULL,
                user_created_at TEXT NOT NULL, value INTEGER NOT NULL CHECK(value IN (-1,1,2)),
                created_at TEXT, PRIMARY KEY(post_id,user_id,user_created_at))''')
            conn.execute('INSERT INTO votes(post_id,user_id,user_created_at,value) SELECT post_id,user_id,user_created_at,value FROM votes_previous')
            conn.execute('DROP TABLE votes_previous')
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def safe_return(path):
    # Only local Politics URLs can be used for the first-visit continuation.
    return path if path and path.startswith('/politics/') and not any(c in path for c in ('\\','\r','\n')) else url_for('politics.feed')


@politics_bp.before_request
def require_party():
    if request.endpoint in ('politics.party', 'politics.media', 'politics.move_main', 'politics.depoliticise', 'politics.user_search'):
        return
    if current_user.is_authenticated and current_user.politics_party not in COUNTRY_PARTIES.get(current_user.politics_country, ()):
        destination=url_for('politics.party',next=safe_return(request.full_path.rstrip('?')) if request.method=='GET' else url_for('politics.feed'))
        if request.method!='GET':
            return jsonify(error='Choose your Politics party first.',url=destination),409
        return redirect(destination)


@politics_bp.context_processor
def politics_context():
    from .models import REACTION_TYPES
    return dict(politics_parties=PARTIES,politics_country_parties=COUNTRY_PARTIES,politics_reaction_types=REACTION_TYPES)


@politics_bp.route('/party',methods=['GET','POST'])
@login_required
def party():
    destination=safe_return(request.values.get('next'))
    if request.method=='POST':
        country=request.form.get('country','UK')
        choice=request.form.get('party')
        if country not in COUNTRY_PARTIES or choice not in COUNTRY_PARTIES[country]:
            abort(400,'Choose a valid country and affiliation.')
        # This is an account preference; banned accounts may still choose it.
        current_user.politics_country=country
        current_user.politics_party=choice
        db.session.commit()
        return redirect(destination)
    return render_template('politics/party.html',destination=destination)


@politics_bp.app_context_processor
def depoliticise_link_context():
    # No user lookup/extra database queries are added to normal pages.
    return dict(politics_move_timestamp=lambda joke: joke.created_at.isoformat() if joke.created_at else '')


@politics_bp.get('/staff/users')
@login_required
def user_search():
    if not staff(): abort(403)
    from .models import User
    from sqlalchemy import case,func
    search=request.args.get('q','').strip()[:64]
    query=User.query
    if search:
        query=query.filter(User.username.ilike('%'+search.replace('\\','\\\\').replace('%','\\%').replace('_','\\_')+'%',escape='\\'))
    users=query.order_by(case((func.lower(User.username)=='manchestermattress',0),else_=1),func.lower(User.username)).limit(30).all()
    return jsonify(users=[dict(id=user.id,username=user.username) for user in users])


@politics_bp.get('/staff/depoliticise')
@login_required
def depoliticise():
    if not staff(): abort(403)
    from .models import User,Joke
    from .routes import feed_relationships,load_feed_comment_counts,feed_vote_map,feed_vote_tallies
    with store() as conn:
        pending_cleanup=[row[0] for row in conn.execute('SELECT post_id FROM transfers WHERE completed=0 LIMIT 3')]
    for post_id in pending_cleanup:
        try:
            complete_transfer(post_id)
        except Exception:
            current_app.logger.warning('Politics transfer %s cleanup still pending',post_id)
    user_id=request.args.get('user_id',type=int)
    selected=db.session.get(User,user_id) if user_id else None
    if user_id and selected is None: abort(404)
    page=max(1,request.args.get('page',1,type=int) or 1)
    query=Joke.query.filter(Joke.user_id==user_id) if selected else Joke.query.filter(Joke.id<0)
    # Quarantined material remains quarantined; it is not silently republished.
    query=query.filter(Joke.is_quarantined.is_(False),Joke.review_status.in_(['approved','pending']))
    total=query.count()
    before=request.args.get('before',type=int)
    if before:
        query=query.filter(Joke.id<before)
    batch=query.options(*feed_relationships()).order_by(Joke.id.desc()).limit(21).all()
    jokes=batch[:20]
    load_feed_comment_counts(jokes)
    return render_template('politics/depoliticise.html',selected=selected,jokes=jokes,total=total,page=page,more=len(batch)>20,before=before,
                           vote_map=feed_vote_map(jokes),vote_tallies=feed_vote_tallies(jokes))


@politics_bp.app_template_filter('politics_body')
def politics_body(post):
    from types import SimpleNamespace
    from .joke_formatting import render_joke_body
    return render_joke_body(SimpleNamespace(body=post['body'],body_format=post['body_format'],
        author=SimpleNamespace(is_admin=bool(post['is_admin']),is_moderator=bool(post['is_moderator']))))


def complete_transfer(post_id):
    """Retryable post-commit filesystem/outbox cleanup; DB transfer is already atomic."""
    with store() as conn:
        transfer=conn.execute('SELECT * FROM transfers WHERE post_id=?',(post_id,)).fetchone()
    if not transfer or transfer['completed']:
        return
    snapshot=json.loads(transfer['snapshot'])
    from types import SimpleNamespace
    from .media_storage import delete_joke_media
    from .embed_outbox import enqueue_joke_delete
    # Checks for any remaining references before deleting a shared original file.
    media_snapshot=dict(snapshot['post']);media_snapshot['id']=None
    delete_joke_media(SimpleNamespace(**media_snapshot))
    with store() as conn:
        reused=conn.execute('SELECT 1 FROM accounts.jokes WHERE id=?',(transfer['source_id'],)).fetchone()
    if not reused:
        enqueue_joke_delete(joke_id=transfer['source_id'])
    with store(write=True) as conn:
        conn.execute('UPDATE transfers SET completed=1 WHERE post_id=?',(post_id,))


def move_main_post(joke_id,expected_created_at):
    """Move all content/votes and reputation under a single attached-DB commit.

    Copy files first; failure removes only newly allocated Politics copies.
    A unique source ID + creation timestamp makes retries idempotent, including
    when SQLite reuses the ID of a deleted main-site post.
    """
    try:
        expected=datetime.fromisoformat(expected_created_at)
    except (TypeError,ValueError):
        abort(400,'Missing or invalid post timestamp. Refresh the card.')
    saved=[]
    snapshot=None
    with store() as conn:
        previous=conn.execute('SELECT post_id,source_created_at FROM transfers WHERE source_id=? ORDER BY moved_at DESC',(joke_id,)).fetchall()
        for moved in previous:
            if datetime.fromisoformat(moved['source_created_at'])==expected:
                return moved['post_id']
        row=conn.execute('SELECT * FROM accounts.jokes WHERE id=?',(joke_id,)).fetchone()
        if row is None: abort(404)
        snapshot=dict(row)
    if datetime.fromisoformat(snapshot['created_at'])!=expected:
        abort(409,'This card is out of date. Refresh it before moving the post.')
    if snapshot['is_quarantined'] or snapshot['review_status'] not in ('approved','pending'):
        abort(409,'Only active or pending posts can be moved. Review quarantined posts first.')
    root=Path(current_app.config['POLITICS_ROOT'])
    media={'image':None,'video':None,'thumb':None}
    try:
        for field,source_key,folder,config in (
            ('image','image_filename','uploads','UPLOAD_FOLDER'),
            ('video','video_filename','clips','CLIPS_FOLDER'),
            ('thumb','video_thumb','clip_thumbs','CLIP_THUMBS_FOLDER'),
        ):
            name=snapshot[source_key]
            if not name: continue
            if Path(name).name!=name or name in ('.','..'): abort(409,'Invalid source media filename.')
            source=Path(current_app.config[config])/name
            if not source.is_file(): abort(409,'Source media is missing; nothing has been moved.')
            media[field]=uuid.uuid4().hex+source.suffix
            destination=root/folder/media[field]
            saved.append(destination)
            shutil.copyfile(source,destination)
        with store(write=True) as conn:
            previous=conn.execute('SELECT post_id FROM transfers WHERE source_id=? AND source_created_at=?',(joke_id,snapshot['created_at'])).fetchone()
            if previous:
                for path in saved:path.unlink(missing_ok=True)
                return previous[0]
            current=conn.execute('SELECT * FROM accounts.jokes WHERE id=?',(joke_id,)).fetchone()
            # Votes may change during the copy; content/media/visibility may not.
            compared=('user_id','created_at','body','body_format','image_filename','video_filename','video_thumb','review_status','is_quarantined','JokeAuthUsersOnly')
            if current is None or any(current[key]!=snapshot[key] for key in compared):
                abort(409,'The post changed while copying. Refresh and try again; nothing was moved.')
            votes=[dict(row) for row in conn.execute('SELECT v.*,u.created_at AS user_created_at FROM accounts.votes v LEFT JOIN accounts.users u ON u.id=v.user_id WHERE v.joke_id=?',(joke_id,))]
            comments=[dict(row) for row in conn.execute('SELECT c.*,u.created_at AS user_created_at FROM accounts.comments c LEFT JOIN accounts.users u ON u.id=c.user_id WHERE c.joke_id=? ORDER BY c.id',(joke_id,))]
            reactions=[dict(row) for row in conn.execute('SELECT r.*,u.created_at AS user_created_at FROM accounts.joke_comment_reactions r LEFT JOIN accounts.users u ON u.id=r.user_id WHERE r.comment_id IN (SELECT id FROM accounts.comments WHERE joke_id=?)',(joke_id,))]
            author=conn.execute('SELECT created_at FROM accounts.users WHERE id=?',(current['user_id'],)).fetchone()
            if author is None: abort(409,'The author account no longer exists.')
            score=sum(vote['value'] for vote in votes)
            kind='clips' if current['is_clip'] else 'memes' if current['is_meme'] else 'jokes'
            post_id=conn.execute('''INSERT INTO posts(user_id,user_created_at,kind,body,body_format,auth_only,created_at,status,score,image,video,thumb)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''',(current['user_id'],author[0],kind,current['body'],current['body_format'],current['JokeAuthUsersOnly'],
                current['created_at'].replace(' ','T'),current['review_status'],score,media['image'],media['video'],media['thumb'])).lastrowid
            for vote in votes:
                conn.execute('INSERT INTO votes(post_id,user_id,user_created_at,value,created_at) VALUES(?,?,?,?,?)',(post_id,vote['user_id'],vote['user_created_at'] or 'deleted-account:'+str(vote['user_id']),vote['value'],vote['created_at']))
            comment_map={}
            for comment in comments:
                new_id=conn.execute('INSERT INTO comments(post_id,user_id,user_created_at,body,created_at) VALUES(?,?,?,?,?)',(post_id,comment['user_id'],comment['user_created_at'],comment['body'],(comment['created_at'] or current['created_at']).replace(' ','T'))).lastrowid
                comment_map[comment['id']]=new_id
            for comment in comments:
                if comment.get('quoted_comment_id') in comment_map:
                    conn.execute('UPDATE comments SET quoted_comment_id=? WHERE id=?',(comment_map[comment['quoted_comment_id']],comment_map[comment['id']]))
            for reaction in reactions:
                conn.execute('INSERT INTO comment_reactions(comment_id,user_id,user_created_at,reaction_type,created_at) VALUES(?,?,?,?,?)',(comment_map[reaction['comment_id']],reaction['user_id'],reaction['user_created_at'],reaction['reaction_type'],reaction['created_at']))
            political_delta=score if current['review_status']=='approved' else 0
            conn.execute('UPDATE accounts.users SET reputation=COALESCE(reputation,0)-?,PoliticsReputation=COALESCE(PoliticsReputation,0)+? WHERE id=?',(score,political_delta,current['user_id']))
            # Keep an audit snapshot before deleting normal-site dependent records.
            related={}
            for table,column in [('quarantined_jokes','joke_id'),('joke_comment_reads','joke_id'),('joke_follows','joke_id'),('joke_reports','joke_id')]:
                related[table]=[dict(row) for row in conn.execute(f'SELECT * FROM accounts.{table} WHERE {column}=?',(joke_id,))]
                conn.execute(f'DELETE FROM accounts.{table} WHERE {column}=?',(joke_id,))
            conn.execute('UPDATE accounts.admin_notifications SET target_joke_id=NULL WHERE target_joke_id=?',(joke_id,))
            conn.execute("UPDATE accounts.joke_dupe_pairs SET status='not_dupe',detail=COALESCE(detail,'') || ' [moved to Politics]',reviewed_at=? WHERE status='pending' AND (joke_older_id=? OR joke_newer_id=?)",(datetime.utcnow().isoformat(),joke_id,joke_id))
            conn.execute('DELETE FROM accounts.joke_comment_reactions WHERE comment_id IN (SELECT id FROM accounts.comments WHERE joke_id=?)',(joke_id,))
            conn.execute('UPDATE accounts.comments SET quoted_comment_id=NULL WHERE quoted_comment_id IN (SELECT id FROM accounts.comments WHERE joke_id=?)',(joke_id,))
            conn.execute('DELETE FROM accounts.comments WHERE joke_id=?',(joke_id,))
            conn.execute('DELETE FROM accounts.votes WHERE joke_id=?',(joke_id,))
            conn.execute('DELETE FROM accounts.jokes WHERE id=?',(joke_id,))
            conn.execute("UPDATE accounts.push_events SET url=? WHERE kind='milestone' AND source_id=?",(url_for('politics.detail',post_id=post_id),joke_id))
            # Raw cross-DB SQL deliberately bypasses ORM hooks: record deletion explicitly.
            now=datetime.utcnow().isoformat()
            conn.execute("INSERT INTO accounts.joke_sync_events(joke_id,action,created_at) VALUES(?,'delete',?)",(joke_id,now))
            payload=json.dumps(dict(post=dict(current),votes=votes,comments=comments,reactions=reactions,related=related),separators=(',',':'))
            conn.execute('INSERT INTO transfers(post_id,source_id,source_created_at,snapshot,moved_by,moved_at) VALUES(?,?,?,?,?,?)',(post_id,joke_id,current['created_at'],payload,current_user.id,now))
            conn.execute("INSERT INTO activity(post_id,actor_id,action,created_at) VALUES(?,?,'moved_from_main',?)",(post_id,current_user.id,now))
    except BaseException:
        for path in saved:path.unlink(missing_ok=True)
        raise
    return post_id


@politics_bp.post('/staff/move/<int:joke_id>')
@login_required
def move_main(joke_id):
    if not staff(): abort(403)
    writable()
    post_id=move_main_post(joke_id,request.form.get('created_at'))
    # Release any ORM identity-map snapshots held by the badge/context code.
    db.session.expire_all()
    from .public_cache import clear_public_cache
    clear_public_cache()
    try:
        complete_transfer(post_id)
    except Exception:
        current_app.logger.exception('Politics transfer %s committed; media/outbox cleanup will retry',post_id)
    if request.headers.get('X-Requested-With')=='XMLHttpRequest':
        return jsonify(ok=True,url=url_for('politics.detail',post_id=post_id),post_id=post_id)
    flash('Moved to Politics, including votes, comments and reputation.','success')
    return redirect(url_for('politics.detail',post_id=post_id))
