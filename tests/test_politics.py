"""Politics isolation, score accounting, access control and real image pipeline."""
import io
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

if not os.environ.get('jokeDB','').startswith('/tmp/') or not os.environ.get('POLITICS_ROOT','').startswith('/tmp/'):
    raise RuntimeError('Set jokeDB and POLITICS_ROOT to disposable /tmp/ locations')

from PIL import Image
from flask import g
from app import app, db
from app.models import User, Joke, Vote, Comment
from app.politics import init_politics, store, adjust_rep


class PoliticsTest(unittest.TestCase):
    def setUp(self):
        self.ctx=app.app_context();self.ctx.push()
        self.old={k:app.config.get(k) for k in ('TESTING','CSRF_ENABLED','SESSION_PROTECTION','POLITICS_ROOT')}
        self.tmp=tempfile.TemporaryDirectory(prefix='politics-tests-')
        app.config.update(TESTING=True,CSRF_ENABLED=True,SESSION_PROTECTION=None,POLITICS_ROOT=self.tmp.name)
        # init uses the configured root, not production or another test's path.
        with sqlite3.connect(Path(self.tmp.name)/'politics.db') as conn:
            from app.politics import SCHEMA
            conn.executescript(SCHEMA)
        for f in ('uploads','clips','clip_thumbs','tmp'): (Path(self.tmp.name)/f).mkdir()
        db.drop_all();db.create_all()
        for i in (1,2,3):
            db.session.add(User(id=i,username=f'politics-test-{i}',email=f'{i}@example.test',password_hash='test',needs_moderator=False,is_moderator=i==3,reputation=40))
        db.session.commit()
        self.client=app.test_client();self.login(1)

    def tearDown(self):
        db.session.remove();db.drop_all();app.config.update(self.old)
        self.tmp.cleanup();self.ctx.pop()

    def login(self,user):
        g.pop('_login_user',None)
        with self.client.session_transaction() as sess:
            sess.clear();sess['_user_id']=str(user);sess['_fresh']=True;sess['csrf_token']='test-politics-csrf'

    def post(self,path,data=None,**kwargs):
        return self.client.post(path,data=data,headers={'X-CSRFToken':'test-politics-csrf'},**kwargs)

    def submit(self,body='A political joke'):
        r=self.post('/politics/submit',{'kind':'jokes','body':body})
        self.assertEqual(r.status_code,302,r.data[:500])
        return int(r.location.rsplit('/',1)[1])

    def vote(self,post,value):
        return self.client.post(f'/politics/post/{post}/vote',json={'value':value},headers={'X-CSRFToken':'test-politics-csrf'})

    def test_pages_navigation_and_plain_text_safety(self):
        id=self.submit('<script>alert(1)</script>')
        for path in ('/','/politics/','/politics/jokes','/politics/memes','/politics/clips','/politics/leaderboard',f'/politics/post/{id}','/politics/submit'):
            r=self.client.get(path);self.assertEqual(r.status_code,200,path)
        html=self.client.get(f'/politics/post/{id}').data
        self.assertIn(b'&lt;script&gt;',html);self.assertNotIn(b'<script>alert(1)</script>',html)
        self.assertIn(b'politics.gif',self.client.get('/').data)
        self.assertEqual(Joke.query.count(),0)

    def test_votes_isolated_idempotent_switch_and_remove(self):
        id=self.submit();self.login(2)
        for value,score in ((1,1),(1,1),(-1,-1),(0,0),(1,1)):
            r=self.vote(id,value);self.assertEqual(r.status_code,200);self.assertEqual(r.json['score'],score)
            db.session.expire_all();user=db.session.get(User,1)
            self.assertEqual(user.reputation,40);self.assertEqual(user.politics_reputation,score)
        self.assertEqual(Vote.query.count(),0)
        self.assertIn(b'aria-pressed="true"',self.client.get('/politics/').data)

    def test_equal_normal_id_cannot_be_voted_via_politics(self):
        joke=Joke(id=100,body='normal',user_id=1);db.session.add(joke);db.session.commit();self.login(2)
        self.assertEqual(self.vote(100,1).status_code,404)
        db.session.refresh(joke);self.assertEqual(joke.score,0);self.assertEqual(Vote.query.count(),0)

    def test_self_vote_invalid_value_csrf_and_login(self):
        id=self.submit();self.assertEqual(self.vote(id,1).status_code,403)
        self.login(2);self.assertEqual(self.vote(id,True).status_code,400)
        self.assertEqual(self.client.post(f'/politics/post/{id}/vote',json={'value':1}).status_code,400)
        g.pop('_login_user',None)
        with self.client.session_transaction() as sess:sess.clear()
        self.client=app.test_client()
        g.pop('_login_user',None)
        self.assertEqual(self.client.get('/politics/submit').status_code,302)
        self.assertEqual(self.client.get('/politics/review').status_code,302)

    def test_review_requeue_removal_reverses_only_political_reputation(self):
        id=self.submit();self.login(2);self.vote(id,1)
        self.login(1);u=db.session.get(User,1);u.needs_moderator=True;db.session.commit()
        self.assertEqual(self.post(f'/politics/post/{id}/edit',{'body':'Edited political joke'}).status_code,302)
        db.session.expire_all();self.assertEqual(db.session.get(User,1).politics_reputation,0)
        self.login(2);self.assertEqual(self.client.get(f'/politics/post/{id}').status_code,404)
        self.assertEqual(self.client.get('/politics/review').status_code,403)
        self.login(3);self.assertEqual(self.client.get('/politics/review').status_code,200)
        self.post(f'/politics/post/{id}/moderate',{'action':'approved'})
        db.session.expire_all();self.assertEqual(db.session.get(User,1).politics_reputation,1)
        self.post(f'/politics/post/{id}/moderate',{'action':'removed'})
        self.post(f'/politics/post/{id}/moderate',{'action':'removed'})
        db.session.expire_all();u=db.session.get(User,1)
        self.assertEqual(u.politics_reputation,0);self.assertEqual(u.reputation,40)

    def test_pending_posts_and_images_private_until_approved(self):
        u=db.session.get(User,1);u.needs_moderator=True;db.session.commit()
        image=io.BytesIO();Image.new('RGB',(30,40),'blue').save(image,format='PNG');image.seek(0)
        result=self.post('/politics/submit',{'kind':'memes','body':'Caption','media':(image,'image.png')})
        self.assertEqual(result.status_code,302)
        with store() as conn:post=dict(conn.execute('SELECT * FROM posts').fetchone())
        self.assertEqual(post['status'],'pending');self.assertEqual(Joke.query.count(),0)
        filename=post['image'];self.assertTrue((Path(self.tmp.name)/'uploads'/filename).is_file())
        path=f'/politics/media/uploads/{filename}'
        self.assertEqual(self.client.get(path).status_code,200)
        self.login(2);self.assertEqual(self.client.get(path).status_code,404)
        self.assertEqual(self.client.get('/politics/media/uploads/politics.db').status_code,404)
        self.login(3);self.post(f"/politics/post/{post['id']}/moderate",{'action':'approved'})
        self.login(2);self.assertEqual(self.client.get(path).status_code,200)

    def test_comments_are_separate_and_author_or_staff_remove(self):
        id=self.submit();self.login(2)
        self.assertEqual(self.post(f'/politics/post/{id}/comment',{'body':'<b>A comment</b>'}).status_code,302)
        self.assertEqual(Comment.query.count(),0)
        self.assertIn(b'&lt;b&gt;A comment',self.client.get(f'/politics/post/{id}').data)
        self.login(1);self.assertEqual(self.post('/politics/comment/1/remove').status_code,403)
        self.login(3);self.assertEqual(self.post('/politics/comment/1/remove').status_code,302)
        self.assertNotIn(b'&lt;b&gt;A comment',self.client.get(f'/politics/post/{id}').data)

    def test_search_range_and_normal_feed_separation(self):
        self.submit('UniquePoliticsText')
        self.assertNotIn(b'UniquePoliticsText',self.client.get('/').data)
        self.assertNotIn(b'politics/post/',self.client.get('/search?q=UniquePoliticsText').data)
        self.assertIn(b'UniquePoliticsText',self.client.get('/politics/?q=UniquePoliticsText&sort=best&range=week').data)
        self.assertNotIn(b'UniquePoliticsText',self.client.get('/politics/?q=absent').data)

    def test_transaction_failure_rolls_back_score_and_account_together(self):
        id=self.submit();self.login(2)
        def fail(conn,post,delta):
            adjust_rep(conn,post,delta)
            raise RuntimeError('simulated failure')
        with patch('app.politics.adjust_rep',side_effect=fail):
            with self.assertRaises(RuntimeError):self.vote(id,1)
        with store() as conn:
            self.assertEqual(conn.execute('SELECT score FROM posts').fetchone()[0],0)
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM votes').fetchone()[0],0)
            self.assertEqual(conn.execute('SELECT PoliticsReputation FROM accounts.users WHERE id=1').fetchone()[0],0)

    def test_removed_author_identity_is_not_reused(self):
        id=self.submit();db.session.execute(db.text("UPDATE users SET created_at='2000-01-01 00:00:00.000000' WHERE id=1"));db.session.commit()
        self.login(2);self.vote(id,1)
        db.session.expire_all();self.assertEqual(db.session.get(User,1).politics_reputation,0)
        self.login(1);self.assertEqual(self.post(f'/politics/post/{id}/edit',{'body':'Hijacked'}).status_code,403)

    def test_unauthorised_edit_remove_and_bans(self):
        id=self.submit();self.login(2)
        self.assertEqual(self.post(f'/politics/post/{id}/edit',{'body':'Bad'}).status_code,403)
        self.assertEqual(self.post(f'/politics/post/{id}/moderate',{'action':'removed'}).status_code,403)
        u=db.session.get(User,2);u.ban_until=datetime.utcnow()+timedelta(days=1);db.session.commit()
        self.assertNotEqual(self.vote(id,1).status_code,200)
        with store() as conn:self.assertEqual(conn.execute('SELECT COUNT(*) FROM votes').fetchone()[0],0)

    def test_invalid_upload_leaves_no_files_or_posts(self):
        response=self.post('/politics/submit',{'kind':'memes','media':(io.BytesIO(b'not an image'),'bad.png')})
        self.assertEqual(response.status_code,400)
        self.assertEqual(list((Path(self.tmp.name)/'uploads').iterdir()),[])
        with store() as conn:self.assertEqual(conn.execute('SELECT COUNT(*) FROM posts').fetchone()[0],0)
