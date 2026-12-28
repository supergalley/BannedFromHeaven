import os
import unittest
from unittest.mock import patch
from datetime import datetime,timedelta
if not os.environ.get('jokeDB','').startswith('/tmp/'):raise RuntimeError('Disposable DB required')
from app import app,db
from app.models import User,Joke,Vote,ArchivedJoke
from flask import g
class FinderTest(unittest.TestCase):
 def setUp(self):
  self.ctx=app.app_context();self.ctx.push();self.old=app.config.get('CSRF_ENABLED');app.config.update(TESTING=True,CSRF_ENABLED=True,SESSION_PROTECTION=None)
  db.drop_all();db.create_all();db.session.add_all([User(id=1,username='mod',email='m@example.test',password_hash='test',is_moderator=True),User(id=2,username='writer',email='w@example.test',password_hash='test',reputation=1)])
  db.session.add_all([Joke(id=1,user_id=2,body='A distinctive banana punchline',created_at=datetime.utcnow()-timedelta(days=1)),Joke(id=2,user_id=2,body='A distinctive banana punchline again',score=1)])
  db.session.commit();db.session.add(Vote(user_id=1,joke_id=2,value=1));db.session.commit();self.client=app.test_client()
  with self.client.session_transaction() as s:s['_user_id']='1';s['_fresh']=True;s['csrf_token']='finder-test'
 def tearDown(self):
  db.session.remove();db.drop_all();app.config['CSRF_ENABLED']=self.old;self.ctx.pop()
 def test_search_preview_permissions(self):
  self.assertEqual(self.client.get('/moderation/find-duplicate/2').status_code,200)
  for q in ('banana','1','https://bannedfromheaven.com/jokes/1'):
   r=self.client.get('/moderation/find-duplicate/2/search',query_string={'q':q});self.assertEqual(r.status_code,200);self.assertIn('Keep this original',r.json['html'])
  self.assertEqual(self.client.get('/moderation/find-duplicate/2/confirm/2').status_code,400)
  self.assertEqual(self.client.get('/moderation/find-duplicate/2/confirm/1').status_code,200)
  g.pop('_login_user',None)
  with self.client.session_transaction() as s:s['_user_id']='2'
  self.assertEqual(self.client.get('/moderation/find-duplicate/2').status_code,403)
 def test_archive_and_csrf(self):
  url='/moderation/find-duplicate/2/confirm/1'
  self.assertEqual(self.client.post(url).status_code,400)
  data={'source_date':db.session.get(Joke,2).created_at.isoformat(),'original_date':db.session.get(Joke,1).created_at.isoformat()}
  with patch('app.duplicates.notify_duplicate_removal'),patch('app.embed_outbox.enqueue_joke_delete'):
   response=self.client.post(url,data=data,headers={'X-CSRFToken':'finder-test'})
  self.assertEqual(response.status_code,302);self.assertIsNone(db.session.get(Joke,2));self.assertIsNotNone(db.session.get(Joke,1));self.assertEqual(ArchivedJoke.query.count(),1);self.assertEqual(db.session.get(User,2).reputation,0)
 def test_semantic_fallback(self):
  with patch('app.similarity.mbed_path',return_value=None):
   r=self.client.get('/moderation/find-duplicate/2/search?mode=semantic');self.assertEqual(r.status_code,200);self.assertIn('unavailable',r.json['warning'])
 def test_stored_embedding_avoids_remote_generation(self):
  import tempfile
  from pathlib import Path
  from app.mbed_index import write_mbed
  with tempfile.TemporaryDirectory() as directory:
   path=Path(directory)/'test.mbed';write_mbed(path,[1,2],[[1.,0.],[1.,0.]])
   with patch('app.similarity.mbed_path',return_value=path),patch('app.similarity.remote_embed') as remote:
    r=self.client.get('/moderation/find-duplicate/2/search?mode=semantic');self.assertIn('Keep this original',r.json['html']);remote.assert_not_called()
