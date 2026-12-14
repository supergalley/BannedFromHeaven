"""Backend vote API tests: +1/+2/down, auth 401 JSON, transient DB 503, CSRF."""
from datetime import datetime
import os
import unittest
from unittest.mock import patch

if not os.environ.get("jokeDB", "").startswith("/tmp/"):
    raise RuntimeError("Set jokeDB to a disposable /tmp/ database")

from flask import g
from sqlalchemy.exc import OperationalError

from app import app, db
from app.models import Category, Joke, User


class VoteEndpointTest(unittest.TestCase):
    def setUp(self):
        self.cfg = patch.dict(
            app.config,
            TESTING=True,
            CSRF_ENABLED=True,
            CSRF_MASK_TOKENS=True,
            SESSION_PROTECTION=None,
            SESSION_COOKIE_SECURE=False,
            SECRET_KEY="vote-test-secret",
        )
        self.cfg.start()
        self.ctx = app.app_context()
        self.ctx.push()
        db.drop_all()
        db.create_all()

        author = User(username="author", email="author@t.test", password_hash="x", reputation=1)
        voter = User(username="voter", email="voter@t.test", password_hash="x", reputation=0)
        cat = Category(name="General", slug="general")
        db.session.add_all([author, voter, cat])
        db.session.flush()

        new_joke = Joke(
            user_id=author.id,
            category_id=cat.id,
            body="Recent joke eligible for super vote",
            score=1,
            review_status="approved",
            created_at=datetime(2026, 8, 1, 12, 0, 0),
        )
        old_joke = Joke(
            user_id=author.id,
            category_id=cat.id,
            body="Older joke before cutoff",
            score=1,
            review_status="approved",
            created_at=datetime(2026, 7, 1, 12, 0, 0),
        )
        db.session.add_all([new_joke, old_joke])
        db.session.commit()
        self.author_id = author.id
        self.voter_id = voter.id
        self.new_joke_id = new_joke.id
        self.old_joke_id = old_joke.id
        db.session.remove()
        self.client = app.test_client()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()
        self.cfg.stop()

    def _login(self, uid):
        g.pop("_login_user", None)
        with self.client.session_transaction() as sess:
            sess["_user_id"] = str(uid)
            sess["_fresh"] = True
            sess["csrf_token"] = "vote-csrf-secret"
        return {"X-CSRFToken": "vote-csrf-secret"}

    def test_unauthenticated_vote_returns_401_json_not_html_redirect(self):
        with self.client.session_transaction() as sess:
            sess["csrf_token"] = "anon-csrf"
        r = self.client.post(
            f"/api/jokes/{self.new_joke_id}/vote",
            json={"direction": "up", "strength": 1},
            headers={"X-CSRFToken": "anon-csrf"},
        )
        self.assertEqual(r.status_code, 401)
        self.assertIn("application/json", r.content_type)
        self.assertIn("log in", r.get_json()["error"].lower())

    def test_missing_csrf_returns_400_json(self):
        self._login(self.voter_id)
        r = self.client.post(
            f"/api/jokes/{self.new_joke_id}/vote",
            json={"direction": "up", "strength": 1},
        )
        self.assertEqual(r.status_code, 400)
        self.assertIn("application/json", r.content_type)
        self.assertIn("csrf", r.get_json()["error"].lower())

    def test_tap_super_vote_and_pre_cutoff_grandfathering(self):
        headers = self._login(self.voter_id)

        # Tap +1
        r1 = self.client.post(
            f"/api/jokes/{self.new_joke_id}/vote",
            json={"direction": "up", "strength": 1},
            headers=headers,
        )
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.get_json()["user_vote"], 1)
        self.assertEqual(r1.get_json()["score"], 1)

        # Hold +2 upgrades to super-vote
        r2 = self.client.post(
            f"/api/jokes/{self.new_joke_id}/vote",
            json={"direction": "up", "strength": 2},
            headers=headers,
        )
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(r2.get_json()["user_vote"], 2)
        self.assertEqual(r2.get_json()["score"], 2)
        self.assertEqual(r2.get_json()["tallies"]["super"], 1)

        # Pre-cutoff joke clamps strength=2 to +1
        r_old = self.client.post(
            f"/api/jokes/{self.old_joke_id}/vote",
            json={"direction": "up", "strength": 2},
            headers=headers,
        )
        self.assertEqual(r_old.status_code, 200)
        self.assertEqual(r_old.get_json()["user_vote"], 1)

    def test_own_joke_returns_403_and_db_lock_returns_503_json(self):
        own_headers = self._login(self.author_id)
        r_own = self.client.post(
            f"/api/jokes/{self.new_joke_id}/vote",
            json={"direction": "up", "strength": 1},
            headers=own_headers,
        )
        self.assertEqual(r_own.status_code, 403)
        self.assertIn("own joke", r_own.get_json()["error"].lower())

        voter_headers = self._login(self.voter_id)
        with patch.object(db.session, "commit", side_effect=OperationalError("stmt", {}, Exception("locked"))):
            r_busy = self.client.post(
                f"/api/jokes/{self.new_joke_id}/vote",
                json={"direction": "up", "strength": 1},
                headers=voter_headers,
            )
        self.assertEqual(r_busy.status_code, 503)
        self.assertIn("busy", r_busy.get_json()["error"].lower())
