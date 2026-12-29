"""Selective caching for public aggregate leaderboards and totals on disposable SQLite."""
from datetime import datetime, timedelta
import os
import re
import unittest
from unittest.mock import patch

if not os.environ.get("jokeDB", "").startswith("/tmp/"):
    raise RuntimeError("Set jokeDB to a disposable /tmp/ database")

from flask import g
from sqlalchemy import event

from app import app, db
from app.models import Category, Joke, LoginAudit, PageView, SiteSettings, User, Vote
from app.public_cache import clear_public_cache, get_or_compute
from app.routes import feed_24h_counts


class PublicCacheUnitTest(unittest.TestCase):
    def setUp(self):
        clear_public_cache()
        self.ctx = app.app_context()
        self.ctx.push()

    def tearDown(self):
        clear_public_cache()
        self.ctx.pop()

    def test_ttl_expiry_rollback_switch_and_error_non_caching(self):
        now = [100.0]
        calls = [0]

        def loader():
            calls[0] += 1
            return {"count": calls[0]}

        with patch.dict(app.config, TESTING=True, PUBLIC_CACHE_IN_TESTS=True, PUBLIC_CACHE_ENABLED=True):
            self.assertEqual(get_or_compute(("unit",), 30.0, loader, clock=lambda: now[0]), {"count": 1})
            now[0] += 29.0
            self.assertEqual(get_or_compute(("unit",), 30.0, loader, clock=lambda: now[0]), {"count": 1})
            now[0] += 2.0
            self.assertEqual(get_or_compute(("unit",), 30.0, loader, clock=lambda: now[0]), {"count": 2})

            # Exceptions are never cached
            def failing():
                calls[0] += 1
                raise RuntimeError("transient")

            with self.assertRaises(RuntimeError):
                get_or_compute(("err",), 30.0, failing, clock=lambda: now[0])
            self.assertEqual(get_or_compute(("err",), 30.0, loader, clock=lambda: now[0]), {"count": 4})

            # Rollback switch bypasses cache immediately
            with patch.dict(app.config, PUBLIC_CACHE_ENABLED=False):
                self.assertEqual(get_or_compute(("unit",), 30.0, loader, clock=lambda: now[0]), {"count": 5})
                self.assertEqual(get_or_compute(("unit",), 30.0, loader, clock=lambda: now[0]), {"count": 6})

        # Default TESTING=True without PUBLIC_CACHE_IN_TESTS bypasses cache
        with patch.dict(app.config, TESTING=True, PUBLIC_CACHE_IN_TESTS=False, PUBLIC_CACHE_ENABLED=True):
            self.assertEqual(get_or_compute(("unit",), 30.0, loader, clock=lambda: now[0]), {"count": 7})
            self.assertEqual(get_or_compute(("unit",), 30.0, loader, clock=lambda: now[0]), {"count": 8})


class SelectiveAggregateCachingTest(unittest.TestCase):
    def setUp(self):
        clear_public_cache()
        self.cfg = patch.dict(
            app.config,
            TESTING=True,
            PUBLIC_CACHE_IN_TESTS=True,
            PUBLIC_CACHE_ENABLED=True,
            CSRF_ENABLED=True,
            CSRF_MASK_TOKENS=True,
            SESSION_PROTECTION=None,
            SESSION_COOKIE_SECURE=False,
            SECRET_KEY="cache-test-secret",
        )
        self.cfg.start()
        self.ctx = app.app_context()
        self.ctx.push()
        self.assertTrue(app.config["SQLALCHEMY_DATABASE_URI"].startswith("sqlite:////tmp/"))
        db.drop_all()
        db.create_all()

        self.cat = Category(name="General", slug="general")
        self.alice = User(username="alice", email="alice@t.test", password_hash="x", reputation=15)
        self.bob = User(username="bob", email="bob@t.test", password_hash="x", reputation=4)
        db.session.add_all([self.cat, self.alice, self.bob, SiteSettings(id=1), PageView(page="index", count=1)])
        db.session.flush()

        now = datetime.utcnow()
        j_pub = Joke(user_id=self.alice.id, category_id=self.cat.id, body="Public joke", score=5, review_status="approved", created_at=now)
        j_auth = Joke(user_id=self.alice.id, category_id=self.cat.id, body="Auth joke", score=3, review_status="approved", joke_auth_users_only=True, created_at=now)
        j_meme = Joke(user_id=self.bob.id, category_id=self.cat.id, body="Meme", is_meme=True, score=2, review_status="approved", created_at=now)
        j_clip = Joke(user_id=self.bob.id, category_id=self.cat.id, body="Clip", is_clip=True, score=1, review_status="approved", created_at=now)
        j_old = Joke(user_id=self.alice.id, category_id=self.cat.id, body="Old joke", score=9, review_status="approved", created_at=now - timedelta(days=3))
        db.session.add_all([j_pub, j_auth, j_meme, j_clip, j_old])
        db.session.flush()

        db.session.add_all([
            Vote(user_id=self.bob.id, joke_id=j_pub.id, value=2, created_at=now),
            Vote(user_id=self.alice.id, joke_id=j_meme.id, value=-1, created_at=now),
            LoginAudit(user_id=self.alice.id, username_or_email="alice", success=True, created_at=now),
        ])
        self.alice_id = self.alice.id
        self.cat_id = self.cat.id
        db.session.commit()
        db.session.remove()
        self.client = app.test_client()

    def tearDown(self):
        clear_public_cache()
        db.session.remove()
        db.drop_all()
        self.ctx.pop()
        self.cfg.stop()

    def _capture_queries(self, fn):
        queries = []

        def record(conn, cursor, sql, params, context, many):
            queries.append(sql)

        event.listen(db.engine, "before_cursor_execute", record)
        try:
            result = fn()
        finally:
            event.remove(db.engine, "before_cursor_execute", record)
        return result, queries

    def _login_session(self, client, user_id):
        g.pop("_login_user", None)
        with client.session_transaction() as sess:
            sess["_user_id"] = str(user_id)
            sess["_fresh"] = True

    def test_feed_24h_counts_single_query_cached_and_auth_isolated(self):
        with app.test_request_context("/"):
            anon_first, q1 = self._capture_queries(feed_24h_counts)
            self.assertEqual(anon_first, {"jokes": 1, "memes": 1, "clips": 1})
            self.assertEqual(len(q1), 1)
            # Mutating returned dict must not corrupt cached entry
            anon_first["jokes"] = 999

            anon_second, q2 = self._capture_queries(feed_24h_counts)
            self.assertEqual(anon_second, {"jokes": 1, "memes": 1, "clips": 1})
            self.assertEqual(len(q2), 0)

        # Authenticated visitors see auth-only posts in a separate cache bucket
        with patch("app.routes.current_user") as mock_user:
            mock_user.is_authenticated = True
            auth_first, q3 = self._capture_queries(feed_24h_counts)
            self.assertEqual(auth_first, {"jokes": 2, "memes": 1, "clips": 1})
            self.assertEqual(len(q3), 1)
            auth_second, q4 = self._capture_queries(feed_24h_counts)
            self.assertEqual(auth_second, {"jokes": 2, "memes": 1, "clips": 1})
            self.assertEqual(len(q4), 0)

    def test_homepage_skips_medals_and_24h_queries_when_warm_and_keeps_csrf_fresh(self):
        r1, q1 = self._capture_queries(lambda: self.client.get("/?range=all"))
        g.pop("new_member_names", None)
        r2, q2 = self._capture_queries(lambda: self.client.get("/?range=all"))
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        # Warm request skips 3 user-medal queries + 1 combined feed_24h_counts query
        self.assertEqual(len(q1) - len(q2), 5) # Includes cached weekly downvote badge aggregate.
        self.assertLessEqual(len(q2), 8)
        self.assertFalse(any("sum(votes.value)" in sql.lower() for sql in q2))
        self.assertFalse(any("order by users.reputation desc" in sql.lower() for sql in q2))
        self.assertFalse(any("jokes.is_meme is 0 and jokes.is_clip is 0" in sql.lower() for sql in q2))

        # CSRF masking remains per-response (HTML is never cached)
        tok1 = re.search(r'<meta name="csrf-token" content="([^"]+)"', r1.get_data(as_text=True))
        tok2 = re.search(r'<meta name="csrf-token" content="([^"]+)"', r2.get_data(as_text=True))
        self.assertIsNotNone(tok1)
        self.assertIsNotNone(tok2)
        self.assertNotEqual(tok1.group(1), tok2.group(1))

    def test_wankerboard_and_api_leaderboard_share_cache(self):
        r_api1, q_api1 = self._capture_queries(lambda: self.client.get("/api/v1/leaderboard?range=24h"))
        self.assertEqual(r_api1.status_code, 200)
        data = r_api1.get_json()
        self.assertEqual(data["reputation"][0]["username"], "alice")
        self.assertEqual(data["reputation"][0]["score"], 2)
        self.assertEqual(data["upvoters"][0]["username"], "bob")
        self.assertEqual(data["downvoters"][0]["username"], "alice")
        self.assertEqual(len(q_api1), 3)

        # Second API call hits cache (0 SQL queries)
        r_api2, q_api2 = self._capture_queries(lambda: self.client.get("/api/v1/leaderboard?range=24h"))
        self.assertEqual(r_api2.get_json(), data)
        self.assertEqual(len(q_api2), 0)

        # Logged-in /wankerboard?range=24h reuses the cached leaderboards
        self._login_session(self.client, self.alice_id)
        r_web1, q_web1 = self._capture_queries(lambda: self.client.get("/wankerboard?range=24h"))
        self.assertEqual(r_web1.status_code, 200)
        html = r_web1.get_data(as_text=True)
        self.assertIn("alice", html)
        self.assertIn("bob", html)
        self.assertFalse(any("count(votes.id)" in sql.lower() for sql in q_web1))
        self.assertFalse(any("having" in sql.lower() and "latestvotetime" not in sql.lower() for sql in q_web1))

        # Second /wankerboard call reuses cached leaderboards, medals, and user counts
        r_web2, q_web2 = self._capture_queries(lambda: self.client.get("/wankerboard?range=24h"))
        self.assertEqual(r_web2.status_code, 200)
        self.assertFalse(any("votes" in sql.lower() for sql in q_web2))
        self.assertFalse(any("login_audit" in sql.lower() for sql in q_web2))

    def test_sync_version_caches_total_per_version_and_auth_state(self):
        r1, q1 = self._capture_queries(lambda: self.client.get("/api/v1/sync/version"))
        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r1.get_json()["total_jokes"], 4)
        self.assertTrue(any("count(jokes.id)" in sql.lower() for sql in q1))

        r2, q2 = self._capture_queries(lambda: self.client.get("/api/v1/sync/version"))
        self.assertEqual(r2.get_json()["total_jokes"], 4)
        self.assertFalse(any("count(jokes.id)" in sql.lower() for sql in q2))

        # Adding a new approved joke bumps sync version -> immediate cache miss and fresh total
        db.session.add(Joke(user_id=self.alice_id, category_id=self.cat_id, body="Newest", review_status="approved"))
        db.session.commit()
        r3, q3 = self._capture_queries(lambda: self.client.get("/api/v1/sync/version"))
        self.assertEqual(r3.get_json()["total_jokes"], 5)
        self.assertTrue(any("count(jokes.id)" in sql.lower() for sql in q3))
