"""Incremental feed pagination ('More...') tests on disposable SQLite."""
from datetime import datetime, timedelta
import gzip
import json
import os
import re
import unittest
from unittest.mock import patch

if not os.environ.get("jokeDB", "").startswith("/tmp/"):
    raise RuntimeError("Set jokeDB to a disposable /tmp/ database")

from flask import g
from sqlalchemy import event

from app import app, db
from app.models import Category, Comment, Joke, PageView, SiteSettings, Subcategory, User, Vote
from app.routes import FEED_MAX_SHOW, fetch_feed_jokes


class FeedPaginationTest(unittest.TestCase):
    def setUp(self):
        self.cfg = patch.dict(
            app.config,
            TESTING=True,
            CSRF_ENABLED=True,
            CSRF_MASK_TOKENS=True,
            SESSION_PROTECTION=None,
            SESSION_COOKIE_SECURE=False,
            SECRET_KEY="pagination-test-secret",
        )
        self.cfg.start()
        self.ctx = app.app_context()
        self.ctx.push()
        self.assertTrue(app.config["SQLALCHEMY_DATABASE_URI"].startswith("sqlite:////tmp/"))
        db.drop_all()
        db.create_all()

        self.user = User(username="poster", email="poster@t.test", password_hash="x")
        self.cat_a = Category(name="Dark", slug="dark")
        self.cat_b = Category(name="Wordplay", slug="wordplay")
        db.session.add_all([self.user, self.cat_a, self.cat_b, SiteSettings(id=1), PageView(page="index", count=10)])
        db.session.flush()
        self.sub_a = Subcategory(category_id=self.cat_a.id, name="Short", slug="short")
        db.session.add(self.sub_a)
        db.session.flush()

        base_time = datetime.utcnow() - timedelta(minutes=30)
        self.joke_ids = []
        for i in range(6):
            j = Joke(
                user_id=self.user.id,
                category_id=self.cat_a.id if i < 5 else self.cat_b.id,
                subcategory_id=self.sub_a.id if i < 3 else None,
                body=f"Joke body #{i}",
                score=10 + i,
                review_status="approved",
                created_at=base_time + timedelta(minutes=i),
            )
            db.session.add(j)
            db.session.flush()
            self.joke_ids.append(j.id)
            db.session.add(Comment(joke_id=j.id, user_id=self.user.id, body=f"Comment {i}"))
            db.session.add(Vote(joke_id=j.id, user_id=self.user.id, value=1))

        # Auth-only joke (must never appear for anonymous visitors)
        self.auth_joke = Joke(
            user_id=self.user.id,
            category_id=self.cat_a.id,
            body="Secret auth-only joke",
            score=999,
            review_status="approved",
            joke_auth_users_only=True,
            created_at=base_time + timedelta(minutes=20),
        )
        # Memes for mode + lazy-loading verification
        self.memes = []
        for i in range(5):
            m = Joke(
                user_id=self.user.id,
                category_id=self.cat_a.id,
                body=f"Meme #{i}",
                is_meme=True,
                image_filename=f"meme_{i}.jpg",
                score=i,
                review_status="approved",
                created_at=base_time + timedelta(minutes=i),
            )
            db.session.add(m)
            self.memes.append(m)

        db.session.add(self.auth_joke)
        self.user_id = self.user.id
        db.session.commit()
        db.session.remove()
        self.client = app.test_client()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()
        self.cfg.stop()

    def test_fetch_feed_jokes_offset_returns_non_overlapping_pages(self):
        base = Joke.query.filter_by(is_meme=False, is_clip=False, joke_auth_users_only=False)
        p1, more1 = fetch_feed_jokes(base, "best", 2, offset=0)
        p2, more2 = fetch_feed_jokes(base, "best", 2, offset=2)
        p3, more3 = fetch_feed_jokes(base, "best", 2, offset=4)
        self.assertTrue(more1)
        self.assertTrue(more2)
        self.assertFalse(more3)
        ids = [j.id for j in p1 + p2 + p3]
        self.assertEqual(len(ids), 6)
        self.assertEqual(len(set(ids)), 6)
        self.assertEqual([j.score for j in p1], [15, 14])
        self.assertEqual([j.score for j in p2], [13, 12])
        self.assertEqual([j.score for j in p3], [11, 10])

    def test_api_feed_more_loads_only_next_slice_without_pageview_write_or_n_plus_1(self):
        pv_before = PageView.query.filter_by(page="index").one().count

        queries = []
        record = lambda conn, cur, sql, params, ctx, many: queries.append(sql)
        event.listen(db.engine, "before_cursor_execute", record)
        try:
            resp = self.client.get("/api/feed/more?mode=jokes&range=all&sort=best&offset=2&limit=2")
        finally:
            event.remove(db.engine, "before_cursor_execute", record)

        self.assertEqual(resp.status_code, 200)
        self.assertIn("private", resp.headers.get("Cache-Control", ""))
        self.assertIn("no-store", resp.headers.get("Cache-Control", ""))
        data = resp.get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["count"], 2)
        self.assertEqual(data["next_offset"], 4)
        self.assertTrue(data["has_more"])
        html = data["html"]
        # Contains only slice 2..4 (scores 13, 12 -> Joke body #3, #2)
        self.assertIn("Joke body #3", html)
        self.assertIn("Joke body #2", html)
        self.assertNotIn("Joke body #5", html)
        self.assertNotIn("Joke body #4", html)
        self.assertNotIn("Joke body #1", html)
        self.assertNotIn("Secret auth-only joke", html)
        # Never writes to page_views
        self.assertFalse(any("page_views" in q.lower() for q in queries))
        self.assertEqual(PageView.query.filter_by(page="index").one().count, pv_before)

    def test_api_feed_more_filters_lazy_images_auth_and_max_cap(self):
        # Memes incremental chunk must keep ALL images lazy (never eager)
        r_memes = self.client.get("/api/feed/more?mode=memes&range=all&sort=newest&offset=2&limit=2")
        self.assertEqual(r_memes.status_code, 200)
        mdata = r_memes.get_json()
        self.assertEqual(mdata["count"], 2)
        self.assertTrue(mdata["has_more"])
        self.assertNotIn('loading="eager"', mdata["html"])
        self.assertEqual(mdata["html"].count('loading="lazy"'), 2)

        # Category + subcategory filtering
        r_sub = self.client.get("/api/feed/more?mode=jokes&range=all&sort=newest&category=Dark&subcategory=Short&offset=1&limit=5")
        sdata = r_sub.get_json()
        self.assertEqual(sdata["count"], 2)
        self.assertFalse(sdata["has_more"])
        self.assertIn("Joke body #1", sdata["html"])
        self.assertIn("Joke body #0", sdata["html"])
        self.assertNotIn("Joke body #5", sdata["html"])

        # Authenticated user can see auth-only joke in incremental load
        g.pop("_login_user", None)
        with self.client.session_transaction() as sess:
            sess["_user_id"] = str(self.user_id)
            sess["_fresh"] = True
        r_auth = self.client.get("/api/feed/more?mode=jokes&range=all&sort=best&offset=0&limit=1")
        self.assertIn("Secret auth-only joke", r_auth.get_json()["html"])

        # Hard cap at FEED_MAX_SHOW
        r_cap = self.client.get(f"/api/feed/more?mode=jokes&range=all&offset={FEED_MAX_SHOW}&limit=50")
        cdata = r_cap.get_json()
        self.assertEqual(cdata["count"], 0)
        self.assertFalse(cdata["has_more"])
        self.assertEqual(cdata["html"], "")

    def test_initial_feed_renders_more_button_with_fallback_and_incremental_attrs(self):
        resp = self.client.get("/?range=all&sort=best&show=2")
        self.assertEqual(resp.status_code, 200)
        html = resp.get_data(as_text=True)
        self.assertIn('id="feed-cards-list"', html)
        self.assertIn('id="feed-more-btn"', html)
        self.assertIn('data-more-url="/api/feed/more"', html)
        self.assertIn('data-offset="2"', html)
        self.assertIn('data-mode="jokes"', html)
        self.assertIn('data-range="all"', html)
        self.assertIn('data-sort="best"', html)
        # Fallback link still points to ?show=52 for non-JS clients
        self.assertRegex(html, r'href="[^"]*show=52[^"]*"')

        # Initial memes page keeps first 3 eager and remaining lazy
        rm = self.client.get("/memes?range=all&show=5")
        mhtml = rm.get_data(as_text=True)
        self.assertEqual(len(re.findall(r'loading="eager"', mhtml)), 3)
        self.assertEqual(len(re.findall(r'loading="lazy"', mhtml)), 2)

    def test_api_feed_more_compresses_json_with_gzip_and_respects_negotiation(self):
        r_plain = self.client.get(
            "/api/feed/more?mode=jokes&range=all&sort=best&offset=0&limit=6",
            headers={"Accept-Encoding": "identity"},
        )
        self.assertEqual(r_plain.status_code, 200)
        self.assertNotIn("Content-Encoding", r_plain.headers)

        r_gz = self.client.get(
            "/api/feed/more?mode=jokes&range=all&sort=best&offset=0&limit=6",
            headers={"Accept-Encoding": "gzip"},
        )
        self.assertEqual(r_gz.status_code, 200)
        self.assertEqual(r_gz.headers.get("Content-Encoding"), "gzip")
        self.assertIn("private", r_gz.headers.get("Cache-Control", ""))
        self.assertIn("no-store", r_gz.headers.get("Cache-Control", ""))
        self.assertTrue({"Accept-Encoding", "Cookie"} <= set(r_gz.vary))
        self.assertLess(len(r_gz.data), len(r_plain.data))
        decoded = json.loads(gzip.decompress(r_gz.data).decode("utf-8"))
        self.assertTrue(decoded["ok"])
        self.assertEqual(decoded["count"], 6)
        self.assertEqual(decoded, r_plain.get_json())

        # Rollback switch disables compression
        with patch.dict(app.config, HTML_COMPRESSION_ENABLED=False):
            r_off = self.client.get(
                "/api/feed/more?mode=jokes&range=all&sort=best&offset=0&limit=6",
                headers={"Accept-Encoding": "gzip"},
            )
            self.assertNotIn("Content-Encoding", r_off.headers)
