"""Image edits validate media and preserve existing images until Save succeeds."""
import os
import tempfile
import unittest
from io import BytesIO
from unittest.mock import patch
from PIL import Image

if not os.environ.get('jokeDB', '').startswith('/tmp/'):
    raise RuntimeError('Set jokeDB to a disposable /tmp/ database')
from app import app, db
from app.models import User, Joke

class EditMemeCropTest(unittest.TestCase):
    def setUp(self):
        self.ctx = app.app_context(); self.ctx.push()
        self.folder = tempfile.TemporaryDirectory()
        self.config = patch.dict(app.config, TESTING=True, SECRET_KEY='crop-test', SESSION_PROTECTION=None, UPLOAD_FOLDER=self.folder.name)
        self.config.start()
        db.drop_all(); db.create_all()
        self.owner = User(username='owner', email='owner@example.test', password_hash='test')
        self.other = User(username='other', email='other@example.test', password_hash='test')
        db.session.add_all([self.owner, self.other]); db.session.flush()
        self.joke = Joke(user_id=self.owner.id, body='Original caption', is_meme=True, image_filename='original.png')
        db.session.add(self.joke); db.session.commit()
        Image.new('RGB', (200,100), 'red').save(os.path.join(self.folder.name, 'original.png'))
        self.client = app.test_client(); self.login(self.owner)

    def login(self, user):
        with self.client.session_transaction() as session:
            session['_user_id'] = str(user.id); session['_fresh'] = True

    def tearDown(self):
        db.session.remove(); db.drop_all(); self.config.stop(); self.folder.cleanup(); self.ctx.pop()

    def post(self, media=None):
        data = {'body':'Edited caption', 'type':'meme'}
        if media: data['cropped_image'] = media
        return self.client.post(f'/jokes/{self.joke.id}/edit', data=data)

    def test_existing_image_has_crop_controls_and_full_image_save_keeps_file(self):
        page = self.client.get(f'/jokes/{self.joke.id}/edit').get_data(as_text=True)
        self.assertIn('id="edit-image-crop"', page)
        self.assertIn('/uploads/original.png', page)
        self.assertIn('multipart/form-data', page)
        self.assertEqual(self.post().status_code, 302)
        self.assertEqual(self.joke.image_filename, 'original.png')

    def test_crop_is_processed_and_original_file_survives(self):
        image = BytesIO(); Image.new('RGB', (80,60), 'blue').save(image, format='PNG'); image.seek(0)
        self.assertEqual(self.post((image, 'crop.png')).status_code, 302)
        self.assertNotEqual(self.joke.image_filename, 'original.png')
        with Image.open(os.path.join(self.folder.name, self.joke.image_filename)) as saved:
            self.assertEqual(saved.size, (80,60))
        self.assertTrue(os.path.exists(os.path.join(self.folder.name, 'original.png')))
        self.assertEqual(self.joke.body, 'Edited caption')

    def test_invalid_crop_changes_neither_image_nor_caption(self):
        self.assertEqual(self.post((BytesIO(b'not an image'), 'bad.png')).status_code, 400)
        db.session.refresh(self.joke)
        self.assertEqual(self.joke.image_filename, 'original.png')
        self.assertEqual(self.joke.body, 'Original caption')

    def test_other_user_cannot_crop(self):
        self.login(self.other)
        self.assertEqual(self.post((BytesIO(b'bad'), 'crop.png')).status_code, 403)
        self.assertEqual(self.joke.image_filename, 'original.png')
