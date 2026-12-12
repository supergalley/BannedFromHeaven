import os
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
if not os.environ.get('jokeDB', '').startswith('/tmp/'):
    raise RuntimeError('Use a disposable /tmp database')
from app import app, db
from app.models import User, Joke, JokeDupePair
from app.similarity import fuzzy_candidates, normalize, text_duplicate_score, find_recent_quick_dupes
from app.duplicates import flag_local_text_duplicates, ingest_dupe_pairs

class ShortDuplicateTest(unittest.TestCase):
    def setUp(self):
        self.ctx=app.app_context();self.ctx.push()
        db.drop_all();db.create_all()
        self.user=User(username='dupetest',email='dupetest@example.test',password_hash='test')
        db.session.add(self.user);db.session.flush()
    def tearDown(self):
        db.session.remove();db.drop_all();self.ctx.pop()
    def joke(self, body, **kwargs):
        j=Joke(user_id=self.user.id,body=body,review_status='approved',**kwargs)
        db.session.add(j);db.session.flush();return j
    def test_reported_pair_is_exact_despite_short_length(self):
        old=self.joke('Gone McLean')
        hits=fuzzy_candidates('GONE McLean.',[old])
        self.assertEqual([(j.id,s,m) for j,s,m in hits],[(old.id,1.0,'exact')])
        self.assertEqual(find_recent_quick_dupes('Gone McLean.')[0][2],'exact')
    def test_short_different_punchlines_and_empty_text_do_not_match(self):
        for a,b in [('Gone McLean','Don McLean'),('I love cats','I love bats'),('!!!','?'),('yes','no')]:
            self.assertIsNone(text_duplicate_score(normalize(a),normalize(b)))
        self.assertEqual(text_duplicate_score('ha','ha'),(1.0,'exact'))
    def test_short_fuzzy_threshold_and_long_fuzzy_still_work(self):
        self.assertIsNotNone(text_duplicate_score('a very funny joke indeed','a very funny joke indead'))
        self.assertIsNone(text_duplicate_score('a very funny joke','a very silly joke'))
    def test_backfill_all_history_is_idempotent_and_respects_decisions(self):
        a=self.joke('Gone McLean',created_at=datetime.utcnow()-timedelta(days=1000))
        b=self.joke('Gone McLean.')
        self.assertEqual(flag_local_text_duplicates(),1);db.session.commit()
        pair=JokeDupePair.query.one();self.assertEqual(pair.score,1)
        self.assertEqual(flag_local_text_duplicates(),0)
        pair.status='not_dupe';db.session.commit()
        self.assertEqual(flag_local_text_duplicates(b),0)
        self.assertEqual(pair.status,'not_dupe')
    def test_new_post_checks_old_matches_and_skips_media_and_quarantine(self):
        self.joke('Gone McLean',created_at=datetime.utcnow()-timedelta(days=1000))
        self.joke('Gone McLean',is_meme=True)
        self.joke('Gone McLean',is_quarantined=True)
        new=self.joke('Gone McLean.')
        self.assertEqual(flag_local_text_duplicates(new),1)
        self.assertEqual(JokeDupePair.query.count(),1)
    def test_scanner_ingest_adds_local_exact_matches_even_without_remote_hits(self):
        self.joke('Gone McLean');self.joke('Gone McLean.')
        self.assertEqual(ingest_dupe_pairs([])['added'],1)
        self.assertEqual(ingest_dupe_pairs([])['added'],0)
    def test_submit_queues_an_old_match_even_when_author_confirms_original(self):
        old=self.joke('Gone McLean',created_at=datetime.utcnow()-timedelta(days=1000))
        db.session.commit()
        from unittest.mock import patch
        client=app.test_client()
        with client.session_transaction() as session:
            session['_user_id']=str(self.user.id);session['_fresh']=True
        with patch.dict(app.config, TESTING=True, CSRF_ENABLED=False, SESSION_PROTECTION=None):
            result=client.post('/submit',data={'body':'Gone McLean.','joke_type':'joke','confirm_original':'1'})
        self.assertEqual(result.status_code,302)
        pair=JokeDupePair.query.one()
        self.assertEqual(pair.joke_older_id,old.id)
        self.assertEqual(pair.status,'pending')
