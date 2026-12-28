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
        self.old={k:app.config.get(k) for k in ('TESTING','CSRF_ENABLED','SESSION_PROTECTION','POLITICS_ROOT','UPLOAD_FOLDER','CLIPS_FOLDER','CLIP_THUMBS_FOLDER')}
        self.tmp=tempfile.TemporaryDirectory(prefix='politics-tests-')
        app.config.update(TESTING=True,CSRF_ENABLED=True,SESSION_PROTECTION=None,POLITICS_ROOT=self.tmp.name)
        # init uses the configured root, not production or another test's path.
        with sqlite3.connect(Path(self.tmp.name)/'politics.db') as conn:
            from app.politics import SCHEMA
            conn.executescript(SCHEMA)
        for f in ('uploads','clips','clip_thumbs','tmp'): (Path(self.tmp.name)/f).mkdir()
        for config,folder in [('UPLOAD_FOLDER','normal-images'),('CLIPS_FOLDER','normal-clips'),('CLIP_THUMBS_FOLDER','normal-thumbs')]:
            destination=Path(self.tmp.name)/folder;destination.mkdir();app.config[config]=str(destination)
        self.embed_patch=patch('app.embed_outbox.enqueue_joke_delete',return_value=None);self.embed_patch.start()
        db.drop_all();db.create_all()
        for i in (1,2,3):
            db.session.add(User(id=i,username=f'politics-test-{i}',email=f'{i}@example.test',password_hash='test',needs_moderator=False,is_moderator=i==3,reputation=40,politics_party='Reform'))
        db.session.commit()
        self.client=app.test_client();self.login(1)

    def tearDown(self):
        self.embed_patch.stop()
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
        for path in ('/','/politics/','/politics/jokes','/politics/memes','/politics/clips',f'/politics/post/{id}','/politics/submit'):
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

    def normal_post(self,kind='jokes',private=False,pending=False):
        from app.models import JokeCommentReaction
        user=db.session.get(User,1)
        user.reputation=42
        post=Joke(body='A formatted political joke',body_format='{"ops":[{"insert":"A formatted political joke","attributes":{"bold":true}}]}',user_id=1,score=2,
                  is_meme=kind=='memes',is_clip=kind=='clips',joke_auth_users_only=private,review_status='pending' if pending else 'approved')
        for folder,field,name in [('UPLOAD_FOLDER','image_filename','test.jpg')] if kind=='memes' else ([('CLIPS_FOLDER','video_filename','test.mp4'),('CLIP_THUMBS_FOLDER','video_thumb','thumb.jpg')] if kind=='clips' else []):
            (Path(app.config[folder])/name).write_bytes(b'disposable media payload')
            setattr(post,field,name)
        db.session.add(post);db.session.flush()
        for voter,value in ((1,1),(2,2),(3,-1)):
            db.session.add(Vote(joke_id=post.id,user_id=voter,value=value))
        comment=Comment(joke_id=post.id,user_id=2,body='Keep this discussion')
        db.session.add(comment);db.session.flush()
        reply=Comment(joke_id=post.id,user_id=1,body='Quoted reply',quoted_comment_id=comment.id)
        db.session.add(reply)
        db.session.add(JokeCommentReaction(comment_id=comment.id,user_id=1,reaction_type='like'))
        db.session.commit()
        return post.id,post.created_at.isoformat()

    def transfer(self,id,created):
        return self.post(f'/politics/staff/move/{id}',{'created_at':created})

    def test_first_visit_forces_radio_choice_in_main_account_database(self):
        user=db.session.get(User,1);user.politics_party=None;db.session.commit()
        response=self.client.get('/politics/memes?sort=best')
        self.assertEqual(response.status_code,302);self.assertIn('/politics/party',response.location)
        form=self.client.get(response.location);self.assertEqual(form.status_code,200)
        self.assertEqual(form.data.count(b'type="radio"'),14)
        self.assertEqual(self.post('/politics/party',{'party':'Not a party'}).status_code,400)
        response=self.post('/politics/party',{'party':'Restore','next':'/politics/memes?sort=best'})
        self.assertEqual(response.status_code,302)
        db.session.expire_all();self.assertEqual(db.session.get(User,1).politics_party,'Restore')
        self.assertEqual(self.client.get('/politics/memes').status_code,200)
        self.assertIn(b'politics-party-restore',self.client.get('/politics/').data)

    def test_party_selection_csrf_and_no_external_redirect(self):
        self.assertEqual(self.client.post('/politics/party',data={'party':'Labour'}).status_code,400)
        response=self.post('/politics/party',{'party':'Labour','next':'//evil.example/'})
        self.assertEqual(response.location,'/politics/')
        response=self.post('/politics/party',{'party':'Labour','next':'/politics/\\evil'})
        self.assertEqual(response.location,'/politics/')
        self.assertEqual(self.client.get('/politics/leaderboard').status_code,404)

    def test_move_transfers_supervotes_scores_comments_reactions_and_formatting(self):
        id,created=self.normal_post();self.login(3)
        response=self.transfer(id,created);self.assertEqual(response.status_code,302)
        db.session.expire_all();self.assertIsNone(db.session.get(Joke,id))
        user=db.session.get(User,1);self.assertEqual((user.reputation,user.politics_reputation),(40,2))
        self.assertEqual(Vote.query.count(),0);self.assertEqual(Comment.query.count(),0)
        with store() as conn:
            post=dict(conn.execute('SELECT * FROM posts').fetchone())
            self.assertEqual(post['score'],2)
            self.assertEqual(dict(conn.execute('SELECT user_id,value FROM votes').fetchall()),{1:1,2:2,3:-1})
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM comments').fetchone()[0],2)
            self.assertIsNotNone(conn.execute('SELECT quoted_comment_id FROM comments ORDER BY id DESC').fetchone()[0])
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM comment_reactions').fetchone()[0],1)
            self.assertEqual(conn.execute('SELECT completed FROM transfers').fetchone()[0],1)
            self.assertIsNotNone(conn.execute("SELECT version FROM accounts.joke_sync_events WHERE joke_id=? AND action='delete'",(id,)).fetchone())
        html=self.client.get(response.location).data
        self.assertIn(b'<strong>A formatted political joke</strong>',html)
        self.assertIn(b'Keep this discussion',html)
        self.login(2);self.assertEqual(self.vote(post['id'],-1).json['score'],-1)
        db.session.expire_all();self.assertEqual(db.session.get(User,1).reputation,40)
        self.assertEqual(db.session.get(User,1).politics_reputation,-1)

    def test_move_is_idempotent_including_retry_after_source_id_reuse(self):
        id,created=self.normal_post();self.login(3)
        self.assertEqual(self.transfer(id,created).status_code,302)
        self.assertEqual(self.transfer(id,created).status_code,302)
        new=Joke(id=id,user_id=2,body='New unrelated post',created_at=datetime.utcnow()+timedelta(seconds=1))
        db.session.add(new);db.session.commit()
        self.assertEqual(self.transfer(id,created).status_code,302)
        db.session.expire_all();self.assertIsNotNone(db.session.get(Joke,id))
        self.assertEqual(db.session.get(User,1).politics_reputation,2)
        with store() as conn:self.assertEqual(conn.execute('SELECT COUNT(*) FROM posts').fetchone()[0],1)

    def test_moving_media_copies_to_politics_and_removes_unreferenced_original(self):
        for kind,folder,column in [('memes','uploads','image'),('clips','clips','video')]:
            id,created=self.normal_post(kind=kind);self.login(3)
            self.assertEqual(self.transfer(id,created).status_code,302)
            with store() as conn:
                post=conn.execute('SELECT * FROM posts ORDER BY id DESC LIMIT 1').fetchone()
                self.assertTrue((Path(self.tmp.name)/folder/post[column]).is_file())
            config='UPLOAD_FOLDER' if kind=='memes' else 'CLIPS_FOLDER'
            self.assertFalse((Path(app.config[config])/('test.jpg' if kind=='memes' else 'test.mp4')).exists())
            self.login(1)

    def test_missing_media_blocks_move_and_keeps_scores_and_post(self):
        id,created=self.normal_post(kind='memes');self.login(3)
        (Path(app.config['UPLOAD_FOLDER'])/'test.jpg').unlink()
        self.assertEqual(self.transfer(id,created).status_code,409)
        db.session.expire_all();self.assertIsNotNone(db.session.get(Joke,id));self.assertEqual(db.session.get(User,1).reputation,42)
        with store() as conn:self.assertEqual(conn.execute('SELECT COUNT(*) FROM posts').fetchone()[0],0)

    def test_transfer_failure_after_deletion_rolls_back_both_databases_and_files(self):
        import json
        id,created=self.normal_post(kind='memes');self.login(3)
        real_dumps=json.dumps;called=[]
        def fail_snapshot(value,*args,**kwargs):
            if isinstance(value,dict) and 'post' in value and 'votes' in value:
                called.append(True);raise RuntimeError('snapshot failed')
            return real_dumps(value,*args,**kwargs)
        with patch('app.politics.json.dumps',side_effect=fail_snapshot):
            with self.assertRaises(RuntimeError):self.transfer(id,created)
        self.assertEqual(called,[True]);db.session.expire_all()
        self.assertIsNotNone(db.session.get(Joke,id));self.assertEqual(Vote.query.count(),3)
        self.assertEqual(db.session.get(User,1).reputation,42)
        self.assertEqual(db.session.get(User,1).politics_reputation,0)
        self.assertEqual(list((Path(self.tmp.name)/'uploads').iterdir()),[])
        self.assertTrue((Path(app.config['UPLOAD_FOLDER'])/'test.jpg').is_file())

    def test_move_permissions_csrf_stale_timestamp_and_quarantine(self):
        id,created=self.normal_post()
        self.assertEqual(self.transfer(id,created).status_code,403)
        self.login(3)
        self.assertEqual(self.client.post(f'/politics/staff/move/{id}',data={'created_at':created}).status_code,400)
        self.assertEqual(self.transfer(id,'2000-01-01T00:00:00').status_code,409)
        post=db.session.get(Joke,id);post.is_quarantined=True;db.session.commit()
        self.assertEqual(self.transfer(id,created).status_code,409)
        db.session.expire_all();self.assertIsNotNone(db.session.get(Joke,id))

    def test_private_post_and_media_remain_private_after_move(self):
        id,created=self.normal_post(kind='memes',private=True);self.login(3)
        response=self.transfer(id,created)
        with store() as conn:post=conn.execute('SELECT * FROM posts').fetchone()
        self.client=app.test_client();g.pop('_login_user',None)
        self.assertEqual(self.client.get(response.location).status_code,404)
        self.assertEqual(self.client.get('/politics/media/uploads/'+post['image']).status_code,404)
        self.assertNotIn(b'A formatted political joke',self.client.get('/politics/memes').data)

    def test_depoliticise_search_and_staff_review(self):
        user=User(username='manchestermattress',email='special@example.test',password_hash='test',needs_moderator=False)
        db.session.add(user);db.session.commit()
        id,created=self.normal_post();self.login(3)
        self.assertEqual(self.client.get('/politics/staff/users').json['users'][0]['username'],'manchestermattress')
        self.assertEqual(len(self.client.get('/politics/staff/users?q=politics-test-1').json['users']),1)
        response=self.client.get('/politics/staff/depoliticise?user_id=1')
        self.assertEqual(response.status_code,200)
        self.assertIn(b'&gt;Politics',response.data)
        self.assertIn(b'A formatted political joke',response.data)
        self.assertEqual(self.client.get('/moderation/room').status_code,200)
        self.assertIn(b'De-Politicise',self.client.get('/moderation/room').data)
        self.login(2);self.assertEqual(self.client.get('/politics/staff/users').status_code,403)
        self.assertEqual(self.client.get('/politics/staff/depoliticise?user_id=1').status_code,403)

    def test_main_badges_visible_in_politics_and_political_votes_do_not_change_them(self):
        from flask import template_rendered
        contexts=[]
        def capture(sender,template,context,**extra):contexts.append(context.get('user_medals'))
        template_rendered.connect(capture,app)
        try:
            self.client.get('/politics/')
            before=contexts[-1]
            user=db.session.get(User,1);user.politics_reputation=1000000;db.session.commit()
            response=self.client.get('/politics/')
            self.assertEqual(before,contexts[-1])
            self.assertIn(b'politics-party-reform',response.data)
            self.assertIn(b'medal-badge-alltime',response.data)
            self.assertNotIn(b'href="/politics/leaderboard"',response.data)
        finally:template_rendered.disconnect(capture,app)

    def test_old_politics_schema_upgrades_without_losing_votes(self):
        from app.politics import migrate_politics
        with sqlite3.connect(':memory:') as conn:
            conn.executescript('''CREATE TABLE posts(id INTEGER PRIMARY KEY,body TEXT);CREATE TABLE comments(id INTEGER PRIMARY KEY);
            CREATE TABLE votes(post_id INTEGER,user_id INTEGER,user_created_at TEXT,value INTEGER CHECK(value IN (-1,1)),PRIMARY KEY(post_id,user_id,user_created_at));
            INSERT INTO votes VALUES(1,2,'old',1);''')
            migrate_politics(conn)
            self.assertEqual(conn.execute('SELECT value FROM votes').fetchone()[0],1)
            conn.execute("INSERT INTO votes(post_id,user_id,user_created_at,value) VALUES(1,3,'new',2)")
            self.assertIn('auth_only',{r[1] for r in conn.execute('PRAGMA table_info(posts)')})

    def test_shared_source_media_is_retained_for_other_normal_post(self):
        id,created=self.normal_post(kind='memes')
        db.session.add(Joke(user_id=2,body='Other meme',is_meme=True,image_filename='test.jpg'));db.session.commit()
        self.login(3);self.assertEqual(self.transfer(id,created).status_code,302)
        self.assertTrue((Path(app.config['UPLOAD_FOLDER'])/'test.jpg').is_file())

    def test_post_commit_cleanup_failure_is_retried_without_double_score(self):
        id,created=self.normal_post();self.login(3)
        with patch('app.embed_outbox.enqueue_joke_delete',side_effect=OSError('disposable outbox failure')):
            self.assertEqual(self.transfer(id,created).status_code,302)
        with store() as conn:self.assertEqual(conn.execute('SELECT completed FROM transfers').fetchone()[0],0)
        self.assertEqual(self.transfer(id,created).status_code,302)
        with store() as conn:self.assertEqual(conn.execute('SELECT completed FROM transfers').fetchone()[0],1)
        db.session.expire_all();self.assertEqual(db.session.get(User,1).politics_reputation,2)
        self.assertEqual(self.client.get(f'/jokes/{id}').status_code,302)

    def test_main_button_hidden_for_nonstaff_visible_for_mods(self):
        id,created=self.normal_post()
        self.assertNotIn(b'&gt;Politics',self.client.get('/').data)
        self.login(3)
        self.assertIn(b'&gt;Politics',self.client.get('/').data)
        self.assertIn(b'&gt;Politics',self.client.get(f'/jokes/{id}').data)

    def test_review_pagination_does_not_skip_posts_after_moves(self):
        for n in range(22):db.session.add(Joke(user_id=1,body=f'Review item {n}'))
        db.session.commit();self.login(3)
        response=self.client.get('/politics/staff/depoliticise?user_id=1')
        self.assertIn(b'before=3',response.data)
        newest=db.session.get(Joke,22);created=newest.created_at.isoformat()
        self.transfer(22,created)
        response=self.client.get('/politics/staff/depoliticise?user_id=1&before=3&page=2')
        self.assertIn(b'Review item 0',response.data)
        self.assertIn(b'Review item 1',response.data)
        self.assertNotIn(b'Review item 2</p>',response.data)

    def test_country_switch_us_parties_persist_and_render_colours(self):
        for choice,css in [('Republican','republican'),('Democrat','democrat')]:
            response=self.post('/politics/party',{'country':'USA','party':choice})
            self.assertEqual(response.status_code,302)
            db.session.expire_all();user=db.session.get(User,1)
            self.assertEqual((user.politics_country,user.politics_party),('USA',choice))
            self.assertIn(('politics-party-'+css).encode(),self.client.get('/politics/').data)
            self.assertIn(b'value="USA" id="country-USA" class="form-check-input" required checked',self.client.get('/politics/party').data)

    def test_no_affiliation_available_in_both_countries_with_white_username(self):
        for country in ('UK','USA'):
            self.assertEqual(self.post('/politics/party',{'country':country,'party':'NoAffiliation'}).status_code,302)
            db.session.expire_all();user=db.session.get(User,1)
            self.assertEqual((user.politics_country,user.politics_party),(country,'NoAffiliation'))
            self.assertIn(b'politics-party-none',self.client.get('/politics/').data)

    def test_country_party_validation_and_uk_default_preserve_existing_choice(self):
        form=self.client.get('/politics/party').data
        self.assertIn(b'value="UK" id="country-UK" class="form-check-input" required checked',form)
        for country,party in [('USA','Reform'),('UK','Republican'),('elsewhere','NoAffiliation')]:
            self.assertEqual(self.post('/politics/party',{'country':country,'party':party}).status_code,400)
        db.session.expire_all();user=db.session.get(User,1)
        self.assertEqual((user.politics_country,user.politics_party),('UK','Reform'))

    def test_supervote_switch_clear_and_main_reputation_isolation(self):
        id=self.submit();self.login(2)
        for value,score in [(2,2),(2,2),(1,1),(-1,-1),(2,2),(0,0)]:
            response=self.vote(id,value)
            self.assertEqual(response.status_code,200)
            self.assertEqual(response.json['score'],score)
            db.session.expire_all()
            self.assertEqual(db.session.get(User,1).politics_reputation,score)
            self.assertEqual(db.session.get(User,1).reputation,40)
        self.login(1);self.assertEqual(self.vote(id,2).status_code,403)
