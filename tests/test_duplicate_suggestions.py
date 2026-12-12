"""Author overrides retain all trusted matches for inline moderator review."""
import html
import os
import re
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch
if not os.environ.get('jokeDB', '').startswith('/tmp/'):
    raise RuntimeError('Use a disposable /tmp database')
from app import app, db
from app.models import User, Joke, JokeDupePair
from app.duplicate_suggestions import sign_suggestions, queue_ignored_suggestions
from app.routes import pending_duplicate_queue

class DuplicateSuggestionTest(unittest.TestCase):
    def setUp(self):
        self.ctx=app.app_context();self.ctx.push()
        self.config=patch.dict(app.config,TESTING=True,SECRET_KEY='suggestion-test',CSRF_ENABLED=False,SESSION_PROTECTION=None)
        self.config.start();db.drop_all();db.create_all()
        self.user=User(username='suggestiontest',email='suggestion@example.test',password_hash='test',needs_moderator=False)
        db.session.add(self.user);db.session.flush()
        self.first=self.joke('A different joke about cats')
        self.second=self.joke('Another joke involving dogs')
        db.session.commit()
        self.body='My completely original submission about moon cheese'
        self.client=app.test_client()
        with self.client.session_transaction() as session:
            session['_user_id']=str(self.user.id);session['_fresh']=True
    def tearDown(self):
        db.session.remove();db.drop_all();self.config.stop();self.ctx.pop()
    def joke(self,body,**kwargs):
        j=Joke(user_id=self.user.id,body=body,created_at=datetime.utcnow()-timedelta(days=100),review_status='approved',**kwargs)
        db.session.add(j);db.session.flush();return j
    def test_text_warning_override_queues_every_match_and_preserves_scores(self):
        matches=[(self.first,.83,'embed'),(self.second,.73,'embed')]
        with patch('app.similarity.hard_block_recent_duplicate',return_value=None),patch('app.similarity.find_similar_jokes',return_value=matches),patch('app.similarity.find_recent_quick_dupes',return_value=[]):
            response=self.client.post('/submit',data={'body':self.body,'joke_type':'joke'})
        self.assertEqual(response.status_code,200)
        token=html.unescape(re.search(r'name="suggestion_token" value="([^"]+)"',response.get_data(as_text=True))[1])
        with patch('app.similarity.hard_block_recent_duplicate',return_value=None),patch('app.similarity.find_similar_jokes',side_effect=AssertionError('Do not call X4 again on confirmation')),patch('app.embed_outbox.enqueue_joke_upsert'):
            response=self.client.post('/submit',data={'body':self.body,'joke_type':'joke','confirm_original':'1','suggestion_token':token})
        self.assertEqual(response.status_code,302)
        pairs=JokeDupePair.query.order_by(JokeDupePair.score.desc()).all()
        self.assertEqual([(p.score,p.method,p.status) for p in pairs],[(.83,'embed','pending'),(.73,'embed','pending')])
        self.assertEqual(pending_duplicate_queue().count(),2)
    def test_tampered_and_changed_submission_evidence_rejected(self):
        token=sign_suggestions([(self.first,.8,'embed')],actor_id=self.user.id,body=self.body)
        new=self.joke(self.body)
        with self.assertRaises(ValueError):queue_ignored_suggestions(new,token+'x')
        new.body='Changed entirely'
        with self.assertRaises(ValueError):queue_ignored_suggestions(new,token)
        self.assertEqual(JokeDupePair.query.count(),0)
    def test_existing_decisions_preserved_deleted_and_quarantined_matches_skipped(self):
        new=self.joke(self.body);new.created_at=datetime.utcnow()
        pair=JokeDupePair(joke_older_id=self.first.id,joke_newer_id=new.id,score=.8,status='not_dupe',method='embed')
        db.session.add(pair);db.session.commit()
        token=sign_suggestions([(self.first,.9,'embed'),(self.second,.8,'embed')],actor_id=self.user.id,body=self.body)
        self.second.is_quarantined=True
        self.assertEqual(queue_ignored_suggestions(new,token),0)
        self.assertEqual(pair.status,'not_dupe')
    def test_meme_suggestions_bound_to_the_image(self):
        new=self.joke('caption',is_meme=True,image_filename='image.jpg')
        token=sign_suggestions([(self.first,.9,'image_embed')],actor_id=self.user.id,body='caption',image_filename='image.jpg')
        self.assertEqual(queue_ignored_suggestions(new,token),1)
        self.assertEqual(JokeDupePair.query.one().method,'image_embed')
