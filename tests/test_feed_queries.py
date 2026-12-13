import os
import unittest
from sqlalchemy import event, text
if not os.environ.get('jokeDB','').startswith('/tmp/'):
    raise RuntimeError('Use a disposable /tmp database')
from app import app, db
from app.models import User, Joke, Comment, Category
from app.routes import fetch_feed_jokes

class FeedQueryTest(unittest.TestCase):
    def setUp(self):
        self.ctx=app.app_context();self.ctx.push();db.drop_all();db.create_all()
        for n in range(6):
            user=User(username=f'feed{n}',email=f'feed{n}@example.test',password_hash='test')
            category=Category(name=f'Category {n}',slug=f'cat-{n}')
            db.session.add_all([user,category]);db.session.flush()
            joke=Joke(user_id=user.id,category_id=category.id,body=f'Fixture {n}',score=n,review_status='approved')
            db.session.add(joke);db.session.flush()
            for _ in range(n):db.session.add(Comment(joke_id=joke.id,user_id=user.id,body='Comment'))
        db.session.commit();db.session.remove()
    def tearDown(self):
        db.session.remove();db.drop_all();self.ctx.pop()
    def test_card_data_uses_two_queries_and_counts_without_loading_comment_bodies(self):
        queries=[]
        def record(conn,cursor,sql,params,context,many):queries.append(sql)
        event.listen(db.engine,'before_cursor_execute',record)
        try:
            jokes,more=fetch_feed_jokes(Joke.query,'best',5)
            self.assertTrue(more)
            self.assertEqual([j.score for j in jokes],[5,4,3,2,1])
            self.assertEqual([j.comment_count for j in jokes],[5,4,3,2,1])
            for j in jokes:
                self.assertTrue(j.author.username.startswith('feed'))
                self.assertIsNotNone(j.category.name)
                self.assertIsNone(j.subcategory)
                self.assertNotIn('comments',j.__dict__)
            self.assertEqual(len(queries),2)
            self.assertEqual(fetch_feed_jokes(Joke.query.filter(Joke.id<0),'newest',5),([],False))
        finally:event.remove(db.engine,'before_cursor_execute',record)
    def test_query_indexes_are_created_for_new_databases(self):
        names={r[0] for r in db.session.execute(text("select name from sqlite_master where type='index'"))}
        self.assertTrue({'ix_comments_joke_created','ix_votes_joke_value','ix_votes_positive_created_joke'} <= names)
