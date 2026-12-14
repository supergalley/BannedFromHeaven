"""Tests for coalesced homepage page-view buffering on disposable SQLite."""
import os
import unittest
from unittest.mock import patch

if not os.environ.get("jokeDB", "").startswith("/tmp/"):
    raise RuntimeError("Set jokeDB to a disposable /tmp/ database")

from sqlalchemy import event, text

from app import app, db
from app.models import Category, Joke, PageView, SiteSettings, User
from app.page_views import flush_page_views, record_page_view, reset_page_view_buffer


class PageViewBufferTest(unittest.TestCase):
    def setUp(self):
        reset_page_view_buffer()
        self.cfg = patch.dict(
            app.config,
            TESTING=True,
            PAGEVIEW_BUFFER_IN_TESTS=True,
            PAGEVIEW_BUFFER_ENABLED=True,
            CSRF_ENABLED=False,
            SESSION_PROTECTION=None,
            SECRET_KEY="pv-test-secret",
        )
        self.cfg.start()
        self.ctx = app.app_context()
        self.ctx.push()
        db.drop_all()
        db.create_all()

        u = User(username="pvuser", email="pv@t.test", password_hash="x")
        c = Category(name="General", slug="general")
        db.session.add_all([u, c, SiteSettings(id=1), PageView(page="index", count=100)])
        db.session.flush()
        db.session.add(Joke(user_id=u.id, category_id=c.id, body="PV joke", review_status="approved"))
        db.session.commit()
        db.session.remove()
        self.client = app.test_client()

    def tearDown(self):
        reset_page_view_buffer()
        db.session.remove()
        db.drop_all()
        self.ctx.pop()
        self.cfg.stop()

    def _db_count(self):
        return PageView.query.filter_by(page="index").one().count

    def test_buffers_in_memory_then_flushes_by_batch_and_interval_atomically(self):
        now = [1000.0]
        # 1st hit seeds + persists 1 -> DB=101
        self.assertEqual(record_page_view("index", batch_size=3, flush_interval=30.0, clock=lambda: now[0]), 101)
        self.assertEqual(self._db_count(), 101)

        # Next 2 hits are pure in-memory (no DB write), display count still increments
        self.assertEqual(record_page_view("index", batch_size=3, flush_interval=30.0, clock=lambda: now[0]), 102)
        self.assertEqual(record_page_view("index", batch_size=3, flush_interval=30.0, clock=lambda: now[0]), 103)
        self.assertEqual(self._db_count(), 101)

        # Simulate a sibling worker adding +5 directly in SQLite
        with db.engine.begin() as conn:
            conn.execute(text("UPDATE page_views SET count = count + 5 WHERE page = 'index'"))
        self.assertEqual(self._db_count(), 106)

        # 3rd buffered hit reaches batch_size=3 -> atomic +3 on top of sibling's 106 = 109
        self.assertEqual(record_page_view("index", batch_size=3, flush_interval=30.0, clock=lambda: now[0]), 109)
        self.assertEqual(self._db_count(), 109)

        # Time-based flush after interval elapses
        self.assertEqual(record_page_view("index", batch_size=20, flush_interval=30.0, clock=lambda: now[0]), 110)
        self.assertEqual(self._db_count(), 109)
        now[0] += 31.0
        self.assertEqual(record_page_view("index", batch_size=20, flush_interval=30.0, clock=lambda: now[0]), 111)
        self.assertEqual(self._db_count(), 111)

    def test_homepage_warm_hit_avoids_sqlite_write_and_shutdown_flush_persists(self):
        # Warm up seed
        r1 = self.client.get("/?range=all")
        self.assertEqual(r1.status_code, 200)
        self.assertIn("PV 101", r1.get_data(as_text=True))

        # Second hit must perform ZERO writes to page_views
        queries = []
        record = lambda conn, cur, sql, params, ctx, many: queries.append(sql)
        event.listen(db.engine, "before_cursor_execute", record)
        try:
            r2 = self.client.get("/?range=all")
        finally:
            event.remove(db.engine, "before_cursor_execute", record)

        self.assertEqual(r2.status_code, 200)
        self.assertIn("PV 102", r2.get_data(as_text=True))
        self.assertFalse(any("page_views" in q.lower() for q in queries))
        self.assertEqual(self._db_count(), 101)

        # Explicit flush (e.g. clean worker exit) persists buffered views
        self.assertEqual(flush_page_views("index"), 1)
        self.assertEqual(self._db_count(), 102)

    def test_transient_db_error_preserves_pending_and_does_not_crash(self):
        self.assertEqual(record_page_view("index", batch_size=2), 101)
        self.assertEqual(record_page_view("index", batch_size=2), 102)
        with patch("app.page_views._db_atomic_add", side_effect=RuntimeError("locked")):
            # Flush fails gracefully and keeps buffered delta intact
            self.assertEqual(record_page_view("index", batch_size=2), 103)
        # Subsequent flush persists both buffered views (101 + 2 = 103)
        self.assertEqual(flush_page_views("index"), 2)
        self.assertEqual(self._db_count(), 103)

    def test_initial_write_failure_retains_first_visit_for_retry(self):
        # Cold buffer: first visit's DB write fails -> must NOT be dropped
        with patch("app.page_views._db_atomic_add", side_effect=RuntimeError("locked")):
            self.assertEqual(record_page_view("index", batch_size=20), 1)
        self.assertEqual(self._db_count(), 100)

        # Second visit succeeds -> flushes BOTH visit #1 and visit #2 (+2 total)
        self.assertEqual(record_page_view("index", batch_size=20), 102)
        self.assertEqual(self._db_count(), 102)

        # Also verify explicit flush recovers multiple failed initial visits
        reset_page_view_buffer()
        with patch("app.page_views._db_atomic_add", side_effect=RuntimeError("locked")):
            self.assertEqual(record_page_view("index", batch_size=20), 1)
            self.assertEqual(record_page_view("index", batch_size=20), 2)
        self.assertEqual(self._db_count(), 102)
        self.assertEqual(flush_page_views("index"), 2)
        self.assertEqual(self._db_count(), 104)

    def test_rollback_switch_writes_immediately(self):
        with patch.dict(app.config, PAGEVIEW_BUFFER_ENABLED=False):
            self.assertEqual(record_page_view("index"), 101)
            self.assertEqual(self._db_count(), 101)
            self.assertEqual(record_page_view("index"), 102)
            self.assertEqual(self._db_count(), 102)
