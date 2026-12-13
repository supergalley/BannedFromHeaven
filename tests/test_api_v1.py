import gzip
import json
import os
import unittest

if not os.environ.get('jokeDB', '').startswith('/tmp/'):
    raise RuntimeError('Use a disposable /tmp/ database')

from app import app, db
from app.models import Category, Joke, JokeSyncEvent, Subcategory, User
from app.sync_events import format_version, parse_version


class ApiV1Test(unittest.TestCase):
    def setUp(self):
        self.ctx = app.app_context()
        self.ctx.push()
        app.config.update(TESTING=True, SECRET_KEY='test-secret', SESSION_PROTECTION=None)
        db.drop_all()
        db.create_all()

        self.cat = Category(id=1, slug='dark', name='Dark Humour')
        self.sub = Subcategory(id=1, category_id=1, slug='oneliners', name='One-Liners')
        self.alice = User(id=1, username='alice', email='alice@example.test', needs_moderator=False)
        self.alice.set_password('Password123!')
        self.bob = User(id=2, username='bob', email='bob@example.test', needs_moderator=False)
        self.bob.set_password('Password123!')
        db.session.add_all([self.cat, self.sub, self.alice, self.bob])
        db.session.commit()

        self.client = app.test_client()

    def tearDown(self):
        db.session.remove()
        db.drop_all()
        self.ctx.pop()

    def login(self, username='alice', password='Password123!'):
        r = self.client.post('/api/v1/auth/login', json={'username': username, 'password': password, 'device_name': 'iPhone Test'})
        self.assertEqual(r.status_code, 200, r.data)
        data = r.get_json()
        self.assertTrue(data['ok'])
        return data['token'], {'Authorization': f"Bearer {data['token']}"}

    def test_version_formatting_and_parsing(self):
        self.assertEqual(format_version(6561), 'V000006561')
        self.assertEqual(format_version(199222323), 'V199222323')
        self.assertEqual(parse_version('V199222323'), 199222323)
        self.assertEqual(parse_version('v000006561'), 6561)
        self.assertEqual(parse_version(42), 42)
        self.assertIsNone(parse_version('invalid'))

    def test_auth_lifecycle(self):
        # Bad password fails
        bad = self.client.post('/api/v1/auth/login', json={'username': 'alice', 'password': 'wrong'})
        self.assertEqual(bad.status_code, 401)

        token, headers = self.login('alice')
        me = self.client.get('/api/v1/auth/me', headers=headers)
        self.assertEqual(me.status_code, 200)
        self.assertEqual(me.get_json()['user']['username'], 'alice')

        out = self.client.post('/api/v1/auth/logout', headers=headers)
        self.assertEqual(out.status_code, 200)

        # Revoked token rejected
        me2 = self.client.get('/api/v1/auth/me', headers=headers)
        self.assertEqual(me2.status_code, 401)

    def test_full_bootstrap_and_21_joke_delta_sync(self):
        # Seed 3 initial jokes before first sync
        for i in range(3):
            db.session.add(Joke(body=f'Initial joke number {i} with enough text.', user_id=self.alice.id, category_id=1, subcategory_id=1, review_status='approved'))
        db.session.commit()

        # Bootstrap with gzip
        r = self.client.get('/api/v1/sync/bootstrap', headers={'Accept-Encoding': 'gzip'})
        self.assertEqual(r.status_code, 200)
        raw = gzip.decompress(r.data) if r.headers.get('Content-Encoding') == 'gzip' else r.data
        boot = json.loads(raw.decode('utf-8'))
        self.assertTrue(boot['ok'])
        self.assertEqual(len(boot['jokes']), 3)
        v_start = boot['version']
        v_tag_start = boot['version_tag']
        stats_ts = boot['server_time']

        # Add 21 new jokes -> version must increment by exactly 21!
        for i in range(21):
            db.session.add(Joke(body=f'Fresh delta joke #{i} from the server queue.', user_id=self.bob.id, category_id=1, review_status='approved'))
            db.session.commit()

        ver = self.client.get('/api/v1/sync/version').get_json()
        self.assertEqual(ver['version'], v_start + 21)

        # Poll delta sync using the Vxxxxxxxxx tag!
        delta = self.client.get(f'/api/v1/sync/changes?since={v_tag_start}&stats_since={stats_ts}').get_json()
        self.assertTrue(delta['ok'])
        self.assertFalse(delta['requires_bootstrap'])
        self.assertEqual(delta['delta_count'], 21)
        self.assertEqual(len(delta['upserted']), 21)
        self.assertEqual(delta['deleted_ids'], [])
        self.assertEqual(delta['version'], v_start + 21)

        # Quarantine one joke -> increments by 1 and emits deleted_ids
        v_before_q = delta['version']
        target = Joke.query.order_by(Joke.id.desc()).first()
        target.is_quarantined = True
        db.session.commit()

        delta2 = self.client.get(f'/api/v1/sync/changes?since={v_before_q}').get_json()
        self.assertEqual(delta2['version'], v_before_q + 1)
        self.assertEqual(delta2['deleted_ids'], [target.id])
        self.assertEqual(delta2['upserted'], [])

    def test_voting_does_not_inflate_version_and_syncs_scores(self):
        j = Joke(body='A solid dark joke for voting test.', user_id=self.alice.id, category_id=1, review_status='approved', score=1)
        db.session.add(j)
        db.session.commit()

        ver1 = self.client.get('/api/v1/sync/version').get_json()
        _, bob_headers = self.login('bob')

        # Vote +1
        vr = self.client.post(f'/api/v1/jokes/{j.id}/vote', json={'direction': 'up', 'strength': 1}, headers=bob_headers)
        self.assertEqual(vr.status_code, 200, vr.data)
        self.assertEqual(vr.get_json()['score'], 2)

        # Catalog version V must NOT have bumped!
        ver2 = self.client.get('/api/v1/sync/version').get_json()
        self.assertEqual(ver2['version'], ver1['version'])

        # Score update arrives via stats_since
        ch = self.client.get(f"/api/v1/sync/changes?since={ver1['version_tag']}&stats_since=2020-01-01T00:00:00Z", headers=bob_headers).get_json()
        self.assertEqual(ch['delta_count'], 0)
        self.assertTrue(any(u['id'] == j.id and u['score'] == 2 for u in ch['score_updates']))

    def test_submit_comment_react_message_and_upload_sign(self):
        _, alice_h = self.login('alice')
        _, bob_h = self.login('bob')

        v0 = self.client.get('/api/v1/sync/version').get_json()['version']

        # Submit joke
        sub = self.client.post('/api/v1/jokes', json={
            'body': 'Why did the skeleton avoid the haunted bar? No guts.',
            'category_id': 1,
            'subcategory_id': 1,
        }, headers=alice_h)
        self.assertEqual(sub.status_code, 201, sub.data)
        jdata = sub.get_json()
        self.assertEqual(jdata['version'], v0 + 1)
        jid = jdata['joke']['id']

        # Comment & react
        cr = self.client.post(f'/api/v1/jokes/{jid}/comments', json={'body': 'Classic one!'}, headers=bob_h)
        self.assertEqual(cr.status_code, 201, cr.data)
        cid = cr.get_json()['comment']['id']

        rr = self.client.post(f'/api/v1/comments/{cid}/react', json={'reaction_type': 'haha'}, headers=alice_h)
        self.assertEqual(rr.status_code, 200)
        self.assertEqual(rr.get_json()['counts'].get('haha'), 1)

        # Detail
        det = self.client.get(f'/api/v1/jokes/{jid}', headers=bob_h).get_json()
        self.assertEqual(len(det['comments']), 1)

        # DM
        mr = self.client.post('/api/v1/messages', json={'recipient_username': 'bob', 'subject': 'Hey', 'body': 'Nice comment'}, headers=alice_h)
        self.assertEqual(mr.status_code, 201, mr.data)
        inbox = self.client.get('/api/v1/messages?box=inbox', headers=bob_h).get_json()
        self.assertEqual(inbox['unread_count'], 1)

        # Upload sign
        up = self.client.post('/api/v1/uploads/sign', json={'joke_type': 'meme'}, headers=alice_h)
        self.assertEqual(up.status_code, 200)
        self.assertTrue(up.get_json()['token'])


if __name__ == '__main__':
    unittest.main()
