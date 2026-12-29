import os,unittest
from datetime import datetime,timedelta
if not os.environ.get('jokeDB','').startswith('/tmp/'):raise RuntimeError('Disposable DB required')
from flask import g
from app import app,db
from app.models import User,Joke,Vote
from app.user_display import downvote_badges,display_username
class DownvoteBadgeTest(unittest.TestCase):
 def setUp(self):
  self.ctx=app.app_context();self.ctx.push();app.config['TESTING']=True;db.drop_all();db.create_all()
  db.session.add_all([User(id=i,username=f'user{i}',email=f'{i}@example.test',password_hash='test') for i in (1,2)])
  db.session.commit()
 def tearDown(self):
  db.session.remove();db.drop_all();self.ctx.pop()
 def add(self,value,age=0,own=False):
  joke=Joke(user_id=1 if own else 2,body='Fixture');db.session.add(joke);db.session.flush()
  vote=Vote(user_id=1,joke_id=joke.id,value=value,created_at=datetime.utcnow()-timedelta(days=age));db.session.add(vote);db.session.commit();return vote
 def stats(self):
  g.pop('downvote_badges',None)
  with app.test_request_context('/'):return downvote_badges()
 def test_threshold_self_votes_supervotes_and_expiry(self):
  for _ in range(2):self.add(-1)
  self.assertEqual(self.stats(),{})
  self.add(-1)
  for _ in range(4):self.add(2)
  self.add(1,own=True);self.add(-1,age=8)
  self.assertEqual(self.stats()['user1'],{'down':3,'up':4})
  with app.test_request_context('/'):
   self.assertIn('Last 7 days: ↓3 ↑4',str(display_username('user1')))
  self.add(1);self.assertEqual(self.stats(),{})
 def test_changes_update_latest_without_changing_original(self):
  vote=self.add(1,age=10);original=vote.created_at
  self.assertEqual(vote.latest_vote_time,original)
  vote.value=-1;db.session.commit()
  self.assertEqual(vote.created_at,original);self.assertGreater(vote.latest_vote_time,datetime.utcnow()-timedelta(seconds=5))
  latest=vote.latest_vote_time;vote.value=-1;db.session.commit();self.assertEqual(vote.latest_vote_time,latest)
 def test_zero_upvotes_removal_and_strict_ratio(self):
  votes=[self.add(-1) for _ in range(5)]
  for _ in range(8):self.add(1)
  self.assertEqual(self.stats(),{})
  extra=self.add(-1);self.assertIn('user1',self.stats())
  db.session.delete(extra);db.session.commit();self.assertEqual(self.stats(),{})
