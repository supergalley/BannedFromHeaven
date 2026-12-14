"""Verify Axios and Turnstile are only loaded on pages that use them."""
import os
import unittest
from unittest.mock import patch

if not os.environ.get("jokeDB", "").startswith("/tmp/"):
    raise RuntimeError("Set jokeDB to a disposable /tmp/ database")

from app import app, db
from app.models import Category, ForumThread, Joke, PageView, SiteSettings, User


class SelectiveDependenciesTest(unittest.TestCase):
    def setUp(self):
        self.cfg = patch.dict(
            app.config,
            TESTING=True,
            CSRF_ENABLED=False,
            SESSION_PROTECTION=None,
            SESSION_COOKIE_SECURE=False,
            TURNSTILE_SITE_KEY="test-site-key",
            SECRET_KEY="deps-test-secret",
        )
        self.cfg.start()
        self.ctx = app.app_context()
        self.ctx.push()
        db.drop_all()
        db.create_all()

        u = User(username="depuser", email="dep@t.test", password_hash="x")
        c = Category(name="General", slug="general")
        db.session.add_all([u, c, SiteSettings(id=1), PageView(page="index", count=1)])
        db.session.flush()
        j = Joke(user_id=u.id, category_id=c.id, body="Hello joke", review_status="approved")
        t = ForumThread(user_id=u.id, title="Hello thread", body="Thread body")
        db.session.add_all([j, t])
        db.session.commit()
        self.joke_id = j.id
        self.thread_id = t.id
        self.user_id = u.id
        db.session.remove()
        self.client = app.test_client()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()
        self.cfg.stop()

    def test_homepage_omits_axios_and_turnstile(self):
        html = self.client.get("/?range=all").get_data(as_text=True)
        self.assertNotIn("axios.min.js", html)
        self.assertNotIn("challenges.cloudflare.com/turnstile", html)

    def test_joke_detail_and_forum_thread_include_axios_only(self):
        jhtml = self.client.get(f"/jokes/{self.joke_id}").get_data(as_text=True)
        self.assertIn("axios.min.js", jhtml)
        self.assertNotIn("challenges.cloudflare.com/turnstile", jhtml)

        with self.client.session_transaction() as sess:
            sess["_user_id"] = str(self.user_id)
            sess["_fresh"] = True
        fhtml = self.client.get(f"/forum/{self.thread_id}").get_data(as_text=True)
        self.assertIn("axios.min.js", fhtml)
        self.assertNotIn("challenges.cloudflare.com/turnstile", fhtml)

    def test_register_page_includes_turnstile_only(self):
        rhtml = self.client.get("/auth/register").get_data(as_text=True)
        self.assertIn("challenges.cloudflare.com/turnstile", rhtml)
        self.assertNotIn("axios.min.js", rhtml)
