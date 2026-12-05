import tempfile
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote, urlsplit

from PIL import Image

from django.contrib.auth import get_user_model
from django.core.files.storage import FileSystemStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from .forms import QuestionImageField, QuestionImageUploadForm
from .models import Question, Survey, SurveyCollaborator


class QuestionImageUploadTests(TestCase):
    maximum_size = 20 * 1024 * 1024

    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.owner = users.create_user('question-image-owner')
        cls.editor = users.create_user('question-image-editor')
        cls.coowner = users.create_user('question-image-coowner')
        cls.viewer = users.create_user('question-image-viewer')
        cls.outsider = users.create_user('question-image-outsider')
        cls.survey = Survey.objects.create(creator=cls.owner, title='Question image uploads')
        for actor, role in ((cls.editor, 'editor'), (cls.coowner, 'owner'), (cls.viewer, 'viewer')):
            SurveyCollaborator.objects.create(survey=cls.survey, user=actor, role=role)
        cls.question = Question.objects.create(
            survey=cls.survey, text='Existing image question', question_type='image', order=1,
            subtitle='Preserve this subtitle', media_url='/media/question_images/original.png',
            options=['Preserve options'], is_required=False,
        )

    def setUp(self):
        self.media_root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(override_settings(MEDIA_ROOT=self.media_root, MEDIA_URL='/media/'))
        self.original_path = self.media_root / 'question_images' / 'original.png'
        self.original_path.parent.mkdir()
        self.original_bytes = self.image_bytes(color='red')
        self.original_path.write_bytes(self.original_bytes)
        self.client.force_login(self.owner)
        self.url = reverse('surveys:question_image_upload_ajax', args=[self.question.pk])

    @staticmethod
    def image_bytes(format='PNG', color='blue'):
        stream = BytesIO()
        with Image.new('RGB', (3, 2), color) as image:
            image.save(stream, format=format)
        return stream.getvalue()

    def upload(self, *, name='replacement.png', format='PNG', content_type=None):
        types = {'PNG': 'image/png', 'JPEG': 'image/jpeg', 'GIF': 'image/gif'}
        return SimpleUploadedFile(name, self.image_bytes(format), content_type=content_type or types[format])

    def files(self):
        return {
            path.relative_to(self.media_root).as_posix(): path.read_bytes()
            for path in self.media_root.rglob('*') if path.is_file()
        }

    def state(self):
        return {
            'question': Question.objects.values().get(pk=self.question.pk),
            'survey': Survey.objects.values().get(pk=self.survey.pk),
        }

    def stored_path(self, url):
        return self.media_root / 'question_images' / unquote(urlsplit(url).path.rsplit('/', 1)[-1])

    def assert_unchanged(self, state, files):
        self.assertEqual(self.state(), state)
        self.assertEqual(self.files(), files)
        self.assertEqual(self.original_path.read_bytes(), self.original_bytes)

    def assert_invalid(self, response, state, files):
        self.assertEqual(response.status_code, 400, response.content)
        data = response.json()
        self.assertIs(data['success'], False)
        self.assertIsInstance(data.get('errors'), dict)
        self.assertTrue(data['errors'].get('image'))
        self.assertEqual(data['error'], data['errors']['image'][0])
        self.assert_unchanged(state, files)

    def assert_failed(self, response, state, files, sentinel):
        self.assertEqual(response.status_code, 500, response.content)
        data = response.json()
        self.assertIs(data['success'], False)
        self.assertTrue(data.get('error'))
        self.assertNotIn(sentinel, response.content.decode())
        self.assertNotIn('Traceback', response.content.decode())
        self.assert_unchanged(state, files)

    def assert_success(self, response, *, expected_bytes=None, question=None):
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertIs(data['success'], True)
        self.assertTrue(data.get('url'))
        question = question or self.question
        question.refresh_from_db()
        self.assertEqual(question.media_url, data['url'])
        if expected_bytes is not None:
            self.assertEqual(self.stored_path(data['url']).read_bytes(), expected_bytes)
        self.assertEqual(self.original_path.read_bytes(), self.original_bytes)
        return data['url']

    def test_invalid_image_bytes_are_rejected_without_changing_media_or_storing_files(self):
        state, files = self.state(), self.files()
        with patch('surveys.views.api.FileSystemStorage') as storage:
            response = self.client.post(self.url, {
                'image': SimpleUploadedFile('broken.png', b'not a valid image', content_type='image/png'),
            })
        self.assert_invalid(response, state, files)
        storage.assert_not_called()

    def test_missing_file_returns_friendly_image_error_without_writes(self):
        state, files = self.state(), self.files()
        with patch('surveys.views.api.FileSystemStorage') as storage:
            for data in ({}, {'image': 'an-untrusted-file-name.png'}):
                with self.subTest(data=data):
                    response = self.client.post(self.url, data)
                    self.assert_invalid(response, state, files)
                    self.assertEqual(response.json()['error'], 'Không có file ảnh')
        storage.assert_not_called()

    def test_empty_image_returns_400_without_changing_old_file(self):
        state, files = self.state(), self.files()
        with patch('surveys.views.api.FileSystemStorage') as storage:
            response = self.client.post(self.url, {
                'image': SimpleUploadedFile('empty.png', b'', content_type='image/png'),
            })
        self.assert_invalid(response, state, files)
        storage.assert_not_called()

    def test_verified_png_jpeg_and_gif_are_saved_with_original_bytes(self):
        for format, extension in (('PNG', 'png'), ('JPEG', 'jpg'), ('GIF', 'gif')):
            with self.subTest(format=format):
                previous_files = self.files()
                response = self.client.post(self.url, {'image': self.upload(name=f'photo.{extension}', format=format)})
                self.assert_success(response, expected_bytes=self.image_bytes(format))
                for name, content in previous_files.items():
                    self.assertEqual(self.files()[name], content)

    def test_creator_coowner_and_editor_can_upload_images(self):
        for actor in (self.owner, self.coowner, self.editor):
            with self.subTest(actor=actor.username):
                self.client.force_login(actor)
                response = self.client.post(self.url, {'image': self.upload(name=f'{actor.username}.png')})
                self.assert_success(response, expected_bytes=self.image_bytes())

    def test_upload_remains_compatible_with_every_existing_question_type(self):
        for question_type, _ in Question.QUESTION_TYPES:
            with self.subTest(question_type=question_type):
                question = Question.objects.create(
                    survey=self.survey, text=f'Type {question_type}', question_type=question_type,
                    order=4, media_url='/media/question_images/original.png', options=['Keep'],
                )
                before = Question.objects.values().get(pk=question.pk)
                response = self.client.post(
                    reverse('surveys:question_image_upload_ajax', args=[question.pk]),
                    {'image': self.upload(name=f'{question_type}.png')},
                )
                self.assert_success(response, question=question, expected_bytes=self.image_bytes())
                after = Question.objects.values().get(pk=question.pk)
                self.assertEqual({key: value for key, value in after.items() if key != 'media_url'}, {
                    key: value for key, value in before.items() if key != 'media_url'
                })

    def test_image_mime_labels_do_not_bypass_content_verification(self):
        state, files = self.state(), self.files()
        for content_type in ('image/png', 'image/jpeg', 'image/gif', 'application/octet-stream'):
            with self.subTest(content_type=content_type), patch('surveys.views.api.FileSystemStorage') as storage:
                response = self.client.post(self.url, {
                    'image': SimpleUploadedFile('fake.png', b'plain text, not an image', content_type=content_type),
                })
                self.assert_invalid(response, state, files)
                storage.assert_not_called()

    def test_verified_image_is_accepted_despite_an_inaccurate_declared_mime(self):
        response = self.client.post(self.url, {
            'image': self.upload(content_type='application/pdf'),
        })
        self.assert_success(response, expected_bytes=self.image_bytes())

    def test_valid_image_with_unsupported_extension_is_rejected(self):
        state, files = self.state(), self.files()
        for name in ('image.txt', 'image.svg', 'image.exe'):
            with self.subTest(name=name), patch('surveys.views.api.FileSystemStorage') as storage:
                response = self.client.post(self.url, {'image': self.upload(name=name)})
                self.assert_invalid(response, state, files)
                self.assertEqual(response.json()['error'], 'Định dạng ảnh chưa được hỗ trợ. Vui lòng chọn ảnh khác.')
                storage.assert_not_called()

    def test_truncated_image_header_is_not_treated_as_a_valid_image(self):
        state, files = self.state(), self.files()
        response = self.client.post(self.url, {
            'image': SimpleUploadedFile('truncated.png', self.image_bytes()[:30], content_type='image/png'),
        })
        self.assert_invalid(response, state, files)

    def test_native_form_reports_specific_required_empty_content_and_extension_codes(self):
        cases = (
            (None, 'required'),
            (SimpleUploadedFile('empty.png', b'', content_type='image/png'), 'empty'),
            (SimpleUploadedFile('bad.png', b'broken', content_type='image/png'), 'invalid_image'),
            (self.upload(name='unsupported.txt'), 'invalid_extension'),
        )
        for upload, expected in cases:
            with self.subTest(expected=expected):
                form = QuestionImageUploadForm({}, files={'image': upload} if upload is not None else {})
                self.assertFalse(form.is_valid())
                self.assertEqual(set(form.errors), {'image'})
                self.assertEqual(form.errors.as_data()['image'][0].code, expected)

    def test_exact_twenty_mib_image_is_accepted_at_the_form_boundary(self):
        image = self.image_bytes()
        contents = image + b'\0' * (self.maximum_size - len(image))
        upload = SimpleUploadedFile('boundary.png', contents, content_type='image/png')
        form = QuestionImageUploadForm({}, files={'image': upload})
        self.assertTrue(form.is_valid(), form.errors.as_text())
        self.assertEqual(form.cleaned_data['image'].size, self.maximum_size)
        self.assertEqual(QuestionImageField.MAX_UPLOAD_SIZE, self.maximum_size)
        self.assertEqual(len(self.files()), 1)

    def test_oversize_metadata_is_rejected_before_reading_or_decoding_image(self):
        upload = self.upload()
        upload.size = self.maximum_size + 1
        with patch('PIL.Image.open', side_effect=AssertionError('Image must not be decoded')) as decode:
            with patch.object(upload.file, 'read', side_effect=AssertionError('Image bytes must not be read')) as read:
                form = QuestionImageUploadForm({}, files={'image': upload})
                self.assertFalse(form.is_valid())
        self.assertEqual(form.errors.as_data()['image'][0].code, 'file_too_large')
        self.assertIn('20 MiB', form.errors['image'][0])
        decode.assert_not_called()
        read.assert_not_called()

    def test_oversize_multipart_file_returns_400_before_decode_or_storage(self):
        state, files = self.state(), self.files()
        contents = self.image_bytes()
        upload = SimpleUploadedFile(
            'too-large.png', contents + b'\0' * (self.maximum_size + 1 - len(contents)), content_type='image/png',
        )
        with patch('PIL.Image.open', side_effect=AssertionError('Image must not be decoded')) as decode:
            with patch('surveys.views.api.FileSystemStorage') as storage:
                response = self.client.post(self.url, {'image': upload})
        self.assert_invalid(response, state, files)
        self.assertIn('20 MiB', response.json()['error'])
        decode.assert_not_called()
        storage.assert_not_called()

    def test_media_root_accepts_path_objects_and_strings(self):
        for root in (self.media_root, str(self.media_root)):
            with self.subTest(type=type(root).__name__), override_settings(MEDIA_ROOT=root):
                response = self.client.post(self.url, {'image': self.upload()})
                self.assert_success(response, expected_bytes=self.image_bytes())

    def test_media_url_is_joined_with_one_slash(self):
        for prefix in ('/custom-media', '/custom-media/'):
            with self.subTest(prefix=prefix), override_settings(MEDIA_URL=prefix):
                response = self.client.post(self.url, {'image': self.upload()})
                url = self.assert_success(response, expected_bytes=self.image_bytes())
                self.assertTrue(url.startswith('/custom-media/question_images/'))
                self.assertNotIn('//', url)

    def test_filename_collision_creates_a_distinct_file_and_preserves_old_bytes(self):
        response = self.client.post(self.url, {'image': self.upload(name='original.png')})
        url = self.assert_success(response, expected_bytes=self.image_bytes())
        self.assertNotEqual(url, '/media/question_images/original.png')
        self.assertEqual(len(self.files()), 2)

    def test_success_updates_only_media_url_and_ignores_unrelated_post_fields(self):
        before = self.state()
        response = self.client.post(self.url, {
            'image': self.upload(), 'text': 'Injected title', 'subtitle': 'Injected subtitle',
            'question_type': 'video', 'is_required': 'on', 'order': '999', 'options': ['Injected'],
        })
        self.assert_success(response)
        after = self.state()
        self.assertEqual(after['survey'], before['survey'])
        self.assertEqual({key: value for key, value in after['question'].items() if key != 'media_url'}, {
            key: value for key, value in before['question'].items() if key != 'media_url'
        })

    def test_storage_failure_returns_generic_500_without_mutation(self):
        state, files = self.state(), self.files()
        sentinel = 'PRIVATE_STORAGE_PATH_SENTINEL'
        with patch.object(FileSystemStorage, 'save', side_effect=OSError(sentinel)):
            with patch.object(FileSystemStorage, 'delete') as delete, patch('surveys.views.api.logger.exception'):
                response = self.client.post(self.url, {'image': self.upload(name='original.png')})
        self.assert_failed(response, state, files, sentinel)
        delete.assert_not_called()

    def test_database_write_failure_rolls_back_media_url_and_cleans_only_new_file(self):
        state, files = self.state(), self.files()
        sentinel = 'PRIVATE_DATABASE_WRITE_SENTINEL'
        save = Question.save
        delete = FileSystemStorage.delete
        removed = []

        def persist_then_fail(instance, *args, **kwargs):
            save(instance, *args, **kwargs)
            raise DatabaseError(sentinel)

        def remove_new(storage, name):
            removed.append(name)
            return delete(storage, name)

        with patch.object(Question, 'save', autospec=True, side_effect=persist_then_fail):
            with patch.object(FileSystemStorage, 'delete', autospec=True, side_effect=remove_new):
                with patch('surveys.views.api.logger.exception'):
                    response = self.client.post(self.url, {'image': self.upload(name='original.png')})
        self.assert_failed(response, state, files, sentinel)
        self.assertEqual(len(removed), 1)
        self.assertNotEqual(removed[0], 'original.png')

    def test_file_url_failure_after_storage_cleans_the_new_file(self):
        state, files = self.state(), self.files()
        sentinel = 'PRIVATE_STORAGE_URL_SENTINEL'
        with patch.object(FileSystemStorage, 'url', side_effect=OSError(sentinel)):
            with patch('surveys.views.api.logger.exception'):
                response = self.client.post(self.url, {'image': self.upload()})
        self.assert_failed(response, state, files, sentinel)

    def test_database_failure_does_not_prevent_a_successful_retry(self):
        state, files = self.state(), self.files()
        with patch.object(Question, 'save', side_effect=DatabaseError('RETRY_DB_FAILURE')):
            with patch('surveys.views.api.logger.exception'):
                failed = self.client.post(self.url, {'image': self.upload(name='retry.png')})
        self.assert_failed(failed, state, files, 'RETRY_DB_FAILURE')
        retried = self.client.post(self.url, {'image': self.upload(name='retry.png')})
        url = self.assert_success(retried, expected_bytes=self.image_bytes())
        self.assertTrue(url.endswith('/retry.png'))
        self.assertEqual(len(self.files()), 2)

    def test_viewer_and_outsider_are_denied_before_validation_or_storage(self):
        state, files = self.state(), self.files()
        with patch.object(QuestionImageUploadForm, 'is_valid', side_effect=AssertionError('Unauthorized validation')) as validate:
            with patch('surveys.views.api.FileSystemStorage') as storage:
                for actor in (self.viewer, self.outsider):
                    with self.subTest(actor=actor.username):
                        self.client.force_login(actor)
                        response = self.client.post(self.url, {'image': self.upload()})
                        self.assertEqual(response.status_code, 403)
                        self.assertIs(response.json()['success'], False)
        validate.assert_not_called()
        storage.assert_not_called()
        self.assert_unchanged(state, files)

    def test_foreign_survey_question_is_forbidden(self):
        foreign_survey = Survey.objects.create(creator=self.outsider, title='Another owner')
        foreign = Question.objects.create(survey=foreign_survey, text='Private', question_type='image', order=1)
        with patch.object(QuestionImageUploadForm, 'is_valid') as validate, patch('surveys.views.api.FileSystemStorage') as storage:
            response = self.client.post(
                reverse('surveys:question_image_upload_ajax', args=[foreign.pk]), {'image': self.upload()},
            )
        self.assertEqual(response.status_code, 403)
        foreign.refresh_from_db()
        self.assertEqual(foreign.media_url, '')
        validate.assert_not_called()
        storage.assert_not_called()
        self.assertEqual(len(self.files()), 1)

    def test_deleted_survey_is_hidden_before_validation_for_every_role(self):
        Survey.objects.filter(pk=self.survey.pk).update(is_deleted=True)
        state, files = self.state(), self.files()
        with patch.object(QuestionImageUploadForm, 'is_valid') as validate, patch('surveys.views.api.FileSystemStorage') as storage:
            for actor in (self.owner, self.editor, self.viewer, self.outsider):
                with self.subTest(actor=actor.username):
                    self.client.force_login(actor)
                    response = self.client.post(self.url, {'image': self.upload()})
                    self.assertEqual(response.status_code, 404)
        validate.assert_not_called()
        storage.assert_not_called()
        self.assert_unchanged(state, files)

    def test_missing_question_returns_404_without_storage(self):
        with patch('surveys.views.api.FileSystemStorage') as storage:
            response = self.client.post(
                reverse('surveys:question_image_upload_ajax', args=[self.question.pk + 9999]),
                {'image': self.upload()},
            )
        self.assertEqual(response.status_code, 404)
        storage.assert_not_called()
        self.assertEqual(len(self.files()), 1)

    def test_anonymous_request_redirects_to_login_before_validation(self):
        state, files = self.state(), self.files()
        with patch.object(QuestionImageUploadForm, 'is_valid') as validate, patch('surveys.views.api.FileSystemStorage') as storage:
            response = Client().post(self.url, {'image': self.upload()})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.startswith(reverse('surveys:login')))
        validate.assert_not_called()
        storage.assert_not_called()
        self.assert_unchanged(state, files)

    def test_only_post_is_allowed_before_file_validation(self):
        state, files = self.state(), self.files()
        with patch.object(QuestionImageUploadForm, 'is_valid') as validate, patch('surveys.views.api.FileSystemStorage') as storage:
            for method in ('get', 'head', 'put', 'patch', 'delete', 'options'):
                with self.subTest(method=method):
                    response = getattr(self.client, method)(self.url)
                    self.assertEqual(response.status_code, 405)
                    self.assertEqual(response.headers['Allow'], 'POST')
        validate.assert_not_called()
        storage.assert_not_called()
        self.assert_unchanged(state, files)

    def test_csrf_is_required_for_multipart_upload(self):
        state, files = self.state(), self.files()
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        with patch.object(QuestionImageUploadForm, 'is_valid') as validate, patch('surveys.views.api.FileSystemStorage') as storage:
            response = client.post(self.url, {'image': self.upload()})
        self.assertEqual(response.status_code, 403)
        validate.assert_not_called()
        storage.assert_not_called()
        self.assert_unchanged(state, files)
