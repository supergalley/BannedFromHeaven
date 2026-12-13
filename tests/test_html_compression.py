"""CSRF masking, selective gzip policy and actual forms on disposable SQLite."""
import gzip
import os
import re
import secrets
import unittest
from unittest.mock import patch

if not os.environ.get('jokeDB', '').startswith('/tmp/'):
    raise RuntimeError('Set jokeDB to a disposable /tmp/ database')

from flask import Flask, Response, g, jsonify
from app import app, db
from app.csrf_tokens import mask_token, valid_token
from app.html_compression import compress_public_html, padded_gzip
from app.models import Joke, User


class TokenMaskTest(unittest.TestCase):
    def test_fresh_masks_validate_without_exposing_the_session_secret(self):
        secret = secrets.token_urlsafe(32)
        tokens = {mask_token(secret) for _ in range(30)}
        self.assertEqual(len(tokens), 30)
        for token in tokens:
            self.assertNotIn(secret, token)
            self.assertTrue(valid_token(secret, token))
            self.assertFalse(valid_token(secrets.token_urlsafe(32), token))
        self.assertTrue(valid_token(secret, secret))

    def test_invalid_tokens_fail_closed(self):
        secret = secrets.token_urlsafe(32)
        for token in ['', None, 123, 'm1.', 'm1.☃', 'm1.!!!!',
                      'm1.YQ==', mask_token(secret)[:-3], 'x'*10000, '\ud800']:
            with self.subTest(type=type(token).__name__):
                self.assertFalse(valid_token(secret, token))
        token = mask_token(secret)
        middle = len(token)//2
        changed = token[:middle] + ('A' if token[middle]!='A' else 'B') + token[middle+1:]
        self.assertFalse(valid_token(secret, changed))

    def test_padding_changes_wire_size_without_changing_content(self):
        data = b'<html>fixture</html>'*100
        with patch('app.html_compression.secrets.randbelow', return_value=0):
            small = padded_gzip(data)
        with patch('app.html_compression.secrets.randbelow', return_value=100):
            large = padded_gzip(data)
        self.assertEqual(gzip.decompress(small), data)
        self.assertEqual(gzip.decompress(large), data)
        self.assertEqual(len(large)-len(small), 101)


class CompressionPolicyTest(unittest.TestCase):
    def setUp(self):
        self.app = Flask('compression-policy')
        self.app.config.update(HTML_COMPRESSION_ENABLED=True, CSRF_MASK_TOKENS=True)
        self.body = b'<html>compressible content</html>'*200

    def response(self, endpoint='main.memes', encoding='gzip', status=200,
                 mime='text/html', method='GET', public_detail=False, encoded=False,
                 no_transform=False, size=None):
        with self.app.test_request_context('/fixture',method=method,
                                            headers={'Accept-Encoding':encoding}):
            from flask import request
            request.url_rule = type('Rule', (), {'endpoint':endpoint})()
            g.compressible_public_joke = public_detail
            response = Response(self.body if size is None else b'x'*size,
                                status=status,content_type=mime)
            response.headers['Vary'] = 'Cookie'
            response.headers['ETag'] = '"identity-only"'
            if encoded:
                response.set_data(gzip.compress(self.body))
                response.headers['Content-Encoding'] = 'gzip'
            if no_transform:response.cache_control.no_transform = True
            return compress_public_html(response)

    def test_compressed_response_preserves_content_and_safe_headers(self):
        r = self.response()
        self.assertEqual(r.headers['Content-Encoding'], 'gzip')
        self.assertEqual(gzip.decompress(r.data), self.body)
        self.assertEqual(r.content_length, len(r.data))
        self.assertTrue({'Cookie','Accept-Encoding'} <= set(r.vary))
        self.assertIn('private', r.headers['Cache-Control'])
        self.assertNotIn('public', r.headers['Cache-Control'])
        self.assertNotIn('ETag', r.headers)

    def test_negotiation_and_threshold(self):
        for value in ['', 'identity','br','gzip;q=0','*;q=0',
                      'gzip;q=0.1, identity;q=1']:
            self.assertNotIn('Content-Encoding', self.response(encoding=value).headers)
        self.assertEqual(self.response(encoding='br, gzip').headers['Content-Encoding'],'gzip')
        self.assertEqual(self.response(encoding='*').headers['Content-Encoding'],'gzip')
        self.assertNotIn('Content-Encoding',self.response(size=1023).headers)
        self.assertEqual(self.response(size=1024).headers['Content-Encoding'],'gzip')

    def test_private_non_html_and_non_success_responses_excluded(self):
        for endpoint in ['auth.login','push.status','main.inbox','main.moderators_room',
                         'admin.index','games.index','static','api_v1.jokes']:
            self.assertNotIn('Content-Encoding',self.response(endpoint=endpoint).headers)
        for status in [204,206,301,304,400,403,500]:
            self.assertNotIn('Content-Encoding',self.response(status=status).headers)
        for mime in ['application/json','text/event-stream','image/png','video/mp4']:
            self.assertNotIn('Content-Encoding',self.response(mime=mime).headers)
        self.assertNotIn('Content-Encoding',self.response(method='POST').headers)
        self.assertNotIn('Content-Encoding',self.response(no_transform=True).headers)

    def test_public_detail_requires_an_explicit_visibility_check(self):
        self.assertNotIn('Content-Encoding',self.response(endpoint='main.joke_detail').headers)
        self.assertEqual(self.response(endpoint='main.joke_detail', public_detail=True).headers['Content-Encoding'],'gzip')

    def test_rollback_switches_and_no_double_compression(self):
        r = self.response(encoded=True)
        self.assertEqual(r.data,gzip.compress(self.body))
        for flag in ['HTML_COMPRESSION_ENABLED','CSRF_MASK_TOKENS']:
            with patch.dict(self.app.config,{flag:False}):
                self.assertNotIn('Content-Encoding',self.response().headers)


class ApplicationCompressionTest(unittest.TestCase):
    def setUp(self):
        self.config = patch.dict(app.config,TESTING=True,CSRF_ENABLED=True,
            SECRET_KEY='compression-test',SESSION_PROTECTION=None,
            HTML_COMPRESSION_ENABLED=True,CSRF_MASK_TOKENS=True)
        self.config.start()
        with app.app_context():
            db.drop_all();db.create_all()
            user = User(username='compression-test',email='compression@example.test',
                        password_hash='test',is_admin=True,is_moderator=True)
            db.session.add(user);db.session.flush();self.uid=user.id
            records = [Joke(user_id=user.id,body='public fixture',review_status='approved'),
                       Joke(user_id=user.id,body='auth only',review_status='approved',joke_auth_users_only=True),
                       Joke(user_id=user.id,body='pending fixture',review_status='pending')]
            db.session.add_all(records);db.session.flush();self.ids=[j.id for j in records]
            db.session.commit()
        self.client = app.test_client()
        self.echo = patch.dict(app.view_functions, {'main.report_joke':lambda joke_id:jsonify(ok=True)})
        self.echo.start()

    def tearDown(self):
        self.echo.stop()
        with app.app_context():db.session.remove();db.drop_all()
        self.config.stop()

    def token(self, response):
        body = gzip.decompress(response.data) if response.headers.get('Content-Encoding')=='gzip' else response.data
        return re.search(rb'<meta name="csrf-token" content="([^"]+)"',body)[1].decode()

    def test_compressed_tokens_work_for_forms_ajax_json_and_existing_tabs(self):
        first = self.client.get('/memes?range=all',headers={'Accept-Encoding':'gzip'})
        self.assertEqual(first.headers['Content-Encoding'],'gzip')
        one = self.token(first);two = self.token(self.client.get('/memes?range=all'))
        self.assertNotEqual(one,two)
        with self.client.session_transaction() as session:legacy=session['csrf_token']
        self.assertNotIn(legacy.encode(),gzip.decompress(first.data))
        path=f'/jokes/{self.ids[0]}/report'
        for kwargs in [{'data':{'csrf_token':one}}, {'headers':{'X-CSRFToken':one}},
                       {'headers':{'X-CSRF-Token':two}}, {'json':{'csrf_token':two}},
                       {'data':{'csrf_token':legacy}}]:
            self.assertEqual(self.client.post(path,**kwargs).status_code,200)
        for kwargs in [{},{'headers':{'X-CSRFToken':'invalid'}},
                       {'json':{'csrf_token':'\ud800'}}]:
            self.assertEqual(self.client.post(path,**kwargs).status_code,400)
        other=app.test_client();other.get('/memes')
        self.assertEqual(other.post(path,headers={'X-CSRFToken':one}).status_code,400)

    def test_compression_can_be_disabled_without_breaking_csrf_tokens(self):
        masked=self.token(self.client.get('/memes'))
        with patch.dict(app.config,HTML_COMPRESSION_ENABLED=False):
            response=self.client.get('/memes',headers={'Accept-Encoding':'gzip'})
            self.assertNotIn('Content-Encoding',response.headers)
            self.assertEqual(self.client.post(f'/jokes/{self.ids[0]}/report',
                headers={'X-CSRFToken':masked}).status_code,200)
        with patch.dict(app.config,CSRF_MASK_TOKENS=False):
            response=self.client.get('/memes',headers={'Accept-Encoding':'gzip'})
            self.assertNotIn('Content-Encoding',response.headers)
            self.assertEqual(self.client.post(f'/jokes/{self.ids[0]}/report',
                headers={'X-CSRFToken':masked}).status_code,200)

    def test_public_detail_compresses_but_private_and_pending_do_not(self):
        with self.client.session_transaction() as session:
            session['_user_id']=str(self.uid);session['_fresh']=True
        headers={'Accept-Encoding':'gzip'}
        public=self.client.get(f'/jokes/{self.ids[0]}',headers=headers)
        self.assertEqual(public.status_code,200)
        self.assertEqual(public.headers['Content-Encoding'],'gzip')
        for jid in self.ids[1:]:
            response=self.client.get(f'/jokes/{jid}',headers=headers)
            self.assertEqual(response.status_code,200)
            self.assertNotIn('Content-Encoding',response.headers)
        for path in ['/auth/login','/notifications','/jokes/'+str(self.ids[0])+'/edit']:
            self.assertNotIn('Content-Encoding',self.client.get(path,headers=headers).headers)
