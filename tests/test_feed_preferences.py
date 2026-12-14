"""Tests for server-side feed_range session cookie (eliminates client double-request)."""
from datetime import datetime, timedelta
import os
import unittest
from unittest.mock import patch

if not os.environ.get("jokeDB", "").startswith("/tmp/"):
    raise RuntimeError("Set jokeDB to a disposable /tmp/ database")

from app import app, db
from app.models import Category, Joke, PageView, SiteSettings, User


class FeedPreferencesTest(unittest.TestCase):
    def setUp(self):
        self.cfg = patch.dict(
            app.config,
            TESTING=True,
            CSRF_ENABLED=False,
            SESSION_PROTECTION=None,
            SESSION_COOKIE_SECURE=False,
            SECRET_KEY="prefs-test-secret",
        )
        self.cfg.start()
        self.ctx = app.app_context()
        self.ctx.push()
        db.drop_all()
        db.create_all()

        u = User(username="prefuser", email="pref@t.test", password_hash="x")
        c = Category(name="General", slug="general")
        db.session.add_all([u, c, SiteSettings(id=1), PageView(page="index", count=1)])
        db.session.flush()
        now = datetime.utcnow()
        # 1 joke today, 1 joke 5 days ago, 1 joke 60 days ago
        db.session.add_all([
            Joke(user_id=u.id, category_id=c.id, body="Today joke", review_status="approved", created_at=now),
            Joke(user_id=u.id, category_id=c.id, body="Week joke", review_status="approved", created_at=now - timedelta(days=5)),
            Joke(user_id=u.id, category_id=c.id, body="Ancient joke", review_status="approved", created_at=now - timedelta(days=60)),
        ])
        db.session.commit()
        db.session.remove()
        self.client = app.test_client()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()
        self.cfg.stop()

    def test_explicit_range_sets_session_cookie_and_next_home_request_uses_it(self):
        # Explicit ?range=today sets session cookie feed_range=today (no Max-Age)
        r1 = self.client.get("/?range=today")
        self.assertEqual(r1.status_code, 200)
        cookies = [h for h in r1.headers.getlist("Set-Cookie") if h.startswith("feed_range=")]
        self.assertEqual(len(cookies), 1)
        self.assertIn("feed_range=today", cookies[0])
        self.assertNotIn("Max-Age", cookies[0])
        html1 = r1.get_data(as_text=True)
        self.assertIn("Today joke", html1)
        self.assertNotIn("Ancient joke", html1)

        # Next request to bare / with cookie renders 'today' directly (no redirect needed!)
        r2 = self.client.get("/", headers={"Cookie": "feed_range=today"})
        self.assertEqual(r2.status_code, 200)
        html2 = r2.get_data(as_text=True)
        self.assertIn("Today joke", html2)
        self.assertNotIn("Ancient joke", html2)
        self.assertRegex(html2, r'<option\s+value="today"\s+selected>')

        # /search also honours feed_range cookie on the first request
        fresh_client = app.test_client()
        fresh_client.set_cookie("feed_range", "week")
        rs = fresh_client.get("/search")
        self.assertEqual(rs.status_code, 200)
        self.assertRegex(rs.get_data(as_text=True), r'<option\s+value="week"\s+selected>')

    def test_first_visit_without_cookie_or_param_still_auto_widens_and_sets_no_range_cookie(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        # Only 3 total jokes (< 10), so auto-widen reaches 'all'
        html = r.get_data(as_text=True)
        self.assertIn("Ancient joke", html)
        self.assertRegex(html, r'<option\s+value="all"\s+selected>')
        range_cookies = [h for h in r.headers.getlist("Set-Cookie") if h.startswith("feed_range=")]
        self.assertEqual(range_cookies, [])
