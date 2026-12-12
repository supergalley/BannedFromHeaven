"""Carry server-verified suggestion evidence through the author's confirmation."""
from hashlib import sha256
from flask import current_app
from itsdangerous import URLSafeTimedSerializer, BadData
from . import db
from .models import Joke, JokeDupePair
from .similarity import normalize


def _serializer():
    return URLSafeTimedSerializer(current_app.config['SECRET_KEY'], salt='duplicate-suggestions-v1')


def _fingerprint(body, image_filename):
    return sha256((normalize(body) + '\0' + (image_filename or '')).encode()).hexdigest()


def sign_suggestions(similar, *, actor_id, body, image_filename=None):
    return _serializer().dumps(dict(actor=int(actor_id), content=_fingerprint(body, image_filename),
        matches=[dict(id=int(j.id), score=float(score), method=method) for j,score,method in similar]))


def queue_ignored_suggestions(joke, token):
    """Queue every displayed match. Caller commits; resolved pairs stay resolved."""
    if not token:
        return 0
    try:
        evidence = _serializer().loads(token, max_age=7*24*60*60)
        if evidence['actor'] != joke.user_id or evidence['content'] != _fingerprint(joke.body, joke.image_filename):
            raise ValueError('Suggestion belongs to a different submission')
    except (BadData, KeyError, TypeError) as exc:
        raise ValueError('Invalid or expired duplicate suggestion') from exc
    added = 0
    for match in evidence['matches']:
        other = db.session.get(Joke, match['id'])
        if not other or other.id == joke.id or other.is_quarantined or other.review_status != 'approved':
            continue
        older, newer = sorted([other,joke], key=lambda j:(j.created_at,j.id))
        pair = JokeDupePair.query.filter_by(joke_older_id=older.id,joke_newer_id=newer.id).first()
        if pair:
            if pair.status == 'pending':
                pair.detail = 'User confirmed original on submit'
                if match['score'] > pair.score:
                    pair.score, pair.method = match['score'], match['method']
            continue
        db.session.add(JokeDupePair(joke_older_id=older.id,joke_newer_id=newer.id,
            score=match['score'],method=match['method'],status='pending',
            detail='User confirmed original on submit'))
        added += 1
    return added
