"""Isolated Politics content. Only accounts and PoliticsReputation are shared.

A separate SQLite database is attached to the account database for atomic score
updates. No main Joke/Vote/Comment, duplicate, embedding or notification paths
are used. Media processors accept explicit destinations, never global overrides.
"""
import os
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
 created_at TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('approved','pending','removed')),
 score INTEGER NOT NULL DEFAULT 0, image TEXT, video TEXT, thumb TEXT);
CREATE INDEX IF NOT EXISTS politics_feed_new ON posts(status,kind,created_at DESC,id DESC);
CREATE INDEX IF NOT EXISTS politics_feed_best ON posts(status,kind,score DESC,id DESC);
CREATE INDEX IF NOT EXISTS politics_author ON posts(user_id,user_created_at,created_at);
CREATE TABLE IF NOT EXISTS votes (
 post_id INTEGER NOT NULL REFERENCES posts(id), user_id INTEGER NOT NULL,
 user_created_at TEXT NOT NULL, value INTEGER NOT NULL CHECK(value IN (-1,1)),
 PRIMARY KEY(post_id,user_id,user_created_at));
CREATE TABLE IF NOT EXISTS comments (
 id INTEGER PRIMARY KEY AUTOINCREMENT, post_id INTEGER NOT NULL REFERENCES posts(id),
 user_id INTEGER NOT NULL, user_created_at TEXT, body TEXT NOT NULL, created_at TEXT NOT NULL,
 removed INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS politics_comments_post ON comments(post_id,created_at);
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


@contextmanager
def store(write=False):
    """Atomic cross-database score changes; never change main reputation."""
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
    return post['status'] == 'approved' or staff() or owns(conn, post)


def writable():
    if current_user.is_banned():
        abort(403)


def get_post(conn, post_id):
    post = conn.execute('SELECT p.*,u.username FROM posts p LEFT JOIN accounts.users u ON u.id=p.user_id AND u.created_at IS p.user_created_at WHERE p.id=?', (post_id,)).fetchone()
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
    if days:
        where += ' AND p.created_at>=?'
        args.append((datetime.utcnow()-timedelta(days=days)).isoformat())
    if search:
        where += " AND p.body LIKE ? ESCAPE '\\'"
        args.append('%'+search.replace('\\','\\\\').replace('%','\\%').replace('_','\\_')+'%')
    order = 'p.score DESC,p.id DESC' if sort == 'best' else 'p.id DESC'
    with store() as conn:
        posts = conn.execute(f'''SELECT p.*,u.username,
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
            with tempfile.TemporaryDirectory(dir=root/'tmp') as temporary:
                if kind == 'memes':
                    media['image'] = process_meme_image(request.files.get('media'), upload_folder=temporary)
                else:
                    media['video'], media['thumb'], _, _ = process_clip_video(request.files.get('media'), clips_folder=temporary, thumbs_folder=temporary, temp_folder=temporary)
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
        comments = conn.execute('SELECT c.*,u.username FROM comments c LEFT JOIN accounts.users u ON u.id=c.user_id AND u.created_at IS c.user_created_at WHERE c.post_id=? AND c.removed=0 ORDER BY c.id LIMIT 500', (post_id,)).fetchall()
        editable = staff() or owns(conn,post)
    return render_template('politics/detail.html', post=post, comments=comments, editable=editable)


@politics_bp.post('/post/<int:post_id>/vote')
@login_required
def vote(post_id):
    writable()
    payload = request.get_json(silent=True) or {}
    value = payload.get('value')
    if type(value) is not int or value not in (-1,0,1):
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
            conn.execute('UPDATE posts SET body=? WHERE id=?',(body,post_id))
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
        posts=conn.execute("SELECT p.*,u.username FROM posts p LEFT JOIN accounts.users u ON u.id=p.user_id AND u.created_at IS p.user_created_at WHERE p.status='pending' ORDER BY p.id LIMIT 20").fetchall()
    return render_template('politics/review.html',posts=posts)


@politics_bp.get('/leaderboard')
def leaderboard():
    with store() as conn:
        users=conn.execute('SELECT id,username,PoliticsReputation FROM accounts.users WHERE PoliticsReputation!=0 ORDER BY PoliticsReputation DESC,id LIMIT 100').fetchall()
    return render_template('politics/leaderboard.html',users=users)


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
