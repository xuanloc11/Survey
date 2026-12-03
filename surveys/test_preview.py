from datetime import timedelta
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PIL import Image

from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from .forms import ResponseForm
from .models import Question, Response, ResponseAttachment, Survey, SurveyCollaborator


class _PreviewLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hrefs = []

    def handle_starttag(self, tag, attrs):
        if tag == 'a':
            self.hrefs.extend(value for key, value in attrs if key == 'href')


@override_settings(
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    CLOUDFLARE_TURNSTILE_SITE_KEY='preview-test-site-key',
    CLOUDFLARE_TURNSTILE_SECRET_KEY='preview-test-secret-key',
)
class SurveyPreviewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.owner = users.create_user('preview-owner', email='owner@example.com')
        cls.coowner = users.create_user('preview-coowner', email='coowner@example.com')
        cls.editor = users.create_user('preview-editor', email='editor@example.com')
        cls.viewer = users.create_user('preview-viewer', email='viewer@example.com')
        cls.outsider = users.create_user('preview-outsider', email='outsider@example.com')
        cls.staff_outsider = users.create_user('preview-staff', email='staff@example.com', is_staff=True)
        cls.survey = Survey.objects.create(
            title='Draft preview', creator=cls.owner, is_active=False,
            allow_review_response=False, send_confirmation_email=True,
        )
        for user, role in ((cls.coowner, 'owner'), (cls.editor, 'editor'), (cls.viewer, 'viewer')):
            SurveyCollaborator.objects.create(survey=cls.survey, user=user, role=role)
        cls.text = Question.objects.create(
            survey=cls.survey, text='Your feedback', question_type='text', order=1,
        )
        cls.single = Question.objects.create(
            survey=cls.survey, text='Your rating', question_type='single', order=2,
            options=['Good', 'Excellent'],
        )
        cls.multiple = Question.objects.create(
            survey=cls.survey, text='Your interests', question_type='multiple', order=3,
            options=['Design', 'Research', 'Engineering'],
        )
        cls.upload = Question.objects.create(
            survey=cls.survey, text='Screenshot', question_type='upload', order=4,
            is_required=False,
        )
        for order, kind in enumerate(('section', 'description', 'image', 'video'), 5):
            Question.objects.create(
                survey=cls.survey, text=f'Preview structural {kind}', question_type=kind, order=order,
            )

    def setUp(self):
        self.client.force_login(self.owner)
        self.url = reverse('surveys:survey_preview', args=[self.survey.pk])
        self.builder_url = reverse('surveys:survey_detail', args=[self.survey.pk])
        self.media_dir = self.enterContext(TemporaryDirectory(prefix='survey-preview-'))
        self.enterContext(override_settings(MEDIA_ROOT=Path(self.media_dir)))
        self.storage_save = self.enterContext(patch(
            'django.core.files.storage.FileSystemStorage.save',
            side_effect=AssertionError('Preview must not write uploaded files'),
        ))
        self.captcha = self.enterContext(patch(
            'requests.post', side_effect=AssertionError('Preview must not make captcha HTTP requests'),
        ))
        self.take_mail = self.enterContext(patch(
            'surveys.views.take.send_mail', side_effect=AssertionError('Preview must not send email'),
        ))
        self.mail = self.enterContext(patch(
            'django.core.mail.send_mail', side_effect=AssertionError('Preview must not send email'),
        ))
        self.initial_data = self.submission_data()

    def field(self, question):
        return f'question_{question.pk}'

    def answers(self, **extra):
        return {
            self.field(self.text): '  Useful preview feedback  ',
            self.field(self.single): '1',
            self.field(self.multiple): ['0', '2'],
            **extra,
        }

    def image_upload(self, name='preview.png'):
        output = BytesIO()
        Image.new('RGB', (2, 2), 'blue').save(output, format='PNG')
        return SimpleUploadedFile(name, output.getvalue(), content_type='image/png')

    def submission_data(self):
        return {
            'responses': list(Response.objects.order_by('pk').values()),
            'attachments': list(ResponseAttachment.objects.order_by('pk').values()),
        }

    def participation_markers(self):
        return {
            key: value for key, value in self.client.session.items()
            if key == 'anon_session_id' or key.startswith(('survey_done_', 'survey_response_', 'survey_access_'))
        }

    def assert_no_effects(self, *, before=None, markers=None):
        self.assertEqual(self.submission_data(), self.initial_data if before is None else before)
        self.assertEqual(self.participation_markers(), {} if markers is None else markers)
        self.assertFalse(any(path.is_file() for path in Path(self.media_dir).rglob('*')))
        for mocked in (self.storage_save, self.captcha, self.take_mail, self.mail):
            mocked.assert_not_called()

    def assert_preview(self, response, *, bound, success=False):
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'surveys/survey_management/survey_take.html')
        self.assertIs(response.context['preview_mode'], True)
        self.assertEqual(bool(response.context.get('preview_success')), success)
        self.assertEqual(response.context['back_url'], self.builder_url)
        self.assertFalse(response.context.get('survey_closed'))
        self.assertFalse(response.context.get('need_password'))
        self.assertContains(response, 'id="preview-mode-title"')
        self.assertContains(response, 'Kiểm tra câu trả lời')
        self.assertNotContains(response, 'Gửi phản hồi')
        self.assertNotContains(response, 'id="captcha-area"')
        if success:
            self.assertContains(response, 'id="preview-success"')
        else:
            self.assertNotContains(response, 'id="preview-success"')
        form = response.context['response_form']
        self.assertIsInstance(form, ResponseForm)
        self.assertIs(form.is_bound, bound)
        return form

    def test_preview_route_get_uses_unbound_response_form_without_participation_effects(self):
        self.assertEqual(self.url, f'/survey/{self.survey.pk}/preview/')
        response = self.client.get(
            self.url, self.answers(), HTTP_REFERER='https://example.invalid/untrusted-back-link',
        )
        form = self.assert_preview(response, bound=False)
        self.assertFalse(form.errors)
        self.assertIsNone(form[self.field(self.text)].value())
        self.assertIsNone(form[self.field(self.single)].value())
        self.assertEqual(set(form.fields), {
            self.field(question) for question in (self.text, self.single, self.multiple, self.upload)
        })
        questions = {question.pk: question for question in response.context['questions']}
        self.assertEqual(len(questions), 8)
        self.assertEqual(questions[self.text.pk].answer_field.name, self.field(self.text))
        for question in questions.values():
            if question.question_type in ('section', 'description', 'image', 'video'):
                self.assertIsNone(question.answer_field)
                self.assertContains(response, question.text)
        self.assertIn('no-store', response['Cache-Control'])
        self.assertNotContains(response, 'https://challenges.cloudflare.com/turnstile/v0/api.js')
        self.assert_no_effects()

    def test_creator_coowner_and_editor_can_get_and_validate_preview(self):
        for user in (self.owner, self.coowner, self.editor):
            self.client.force_login(user)
            with self.subTest(user=user.username):
                self.assert_preview(self.client.get(self.url), bound=False)
                response = self.client.post(self.url, self.answers())
                form = self.assert_preview(response, bound=True, success=True)
                self.assertFalse(form.errors)
                self.assert_no_effects()

    def test_viewer_and_outsider_cannot_get_or_post_preview(self):
        for user in (self.viewer, self.outsider, self.staff_outsider):
            self.client.force_login(user)
            for method in ('get', 'post'):
                with self.subTest(user=user.username, method=method):
                    response = getattr(self.client, method)(self.url, self.answers())
                    self.assertEqual(response.status_code, 403)
                    self.assertNotContains(response, 'Your feedback', status_code=403)
                    self.assert_no_effects()

    def test_anonymous_get_and_post_require_login(self):
        self.client.logout()
        for method in ('get', 'post'):
            with self.subTest(method=method):
                response = getattr(self.client, method)(self.url, self.answers() if method == 'post' else {})
                self.assertRedirects(
                    response, f"{reverse('surveys:login')}?next={self.url}",
                    fetch_redirect_response=False,
                )
                self.assert_no_effects()

    def test_deleted_and_missing_surveys_return_404_for_get_and_post(self):
        Survey.objects.filter(pk=self.survey.pk).update(is_deleted=True)
        for url in (self.url, reverse('surveys:survey_preview', args=[999999])):
            for method in ('get', 'post'):
                with self.subTest(url=url, method=method):
                    response = getattr(self.client, method)(url, self.answers())
                    self.assertEqual(response.status_code, 404)
                    self.assert_no_effects()

    def test_preview_rejects_methods_other_than_get_and_post(self):
        for method in ('HEAD', 'PUT', 'PATCH', 'DELETE', 'OPTIONS'):
            with self.subTest(method=method):
                response = self.client.generic(method, self.url)
                self.assertEqual(response.status_code, 405)
                self.assertEqual(set(response['Allow'].split(', ')), {'GET', 'POST'})
                self.assert_no_effects()

    def test_preview_bypasses_each_survey_participation_eligibility_gate(self):
        self.client.force_login(self.editor)
        Response.objects.create(survey=self.survey, respondent=self.editor, response_data={})
        before = self.submission_data()
        now = timezone.now()
        defaults = {
            'is_active': True, 'starts_at': None, 'expires_at': None, 'max_responses': None,
            'password': '', 'whitelist_emails': '', 'one_response_only': False,
        }
        gates = (
            ('draft', {'is_active': False}),
            ('future', {'starts_at': now + timedelta(days=1)}),
            ('expired', {'expires_at': now - timedelta(days=1)}),
            ('full', {'max_responses': 1}),
            ('password', {'password': make_password('preview-is-not-participation')}),
            ('whitelist', {'whitelist_emails': 'someone-else@example.com'}),
            ('prior_response', {'one_response_only': True}),
        )
        for gate, fields in gates:
            with self.subTest(gate=gate):
                Survey.objects.filter(pk=self.survey.pk).update(**{**defaults, **fields})
                self.assert_preview(self.client.get(self.url), bound=False)
                form = self.assert_preview(self.client.post(self.url, self.answers()), bound=True, success=True)
                self.assertFalse(form.errors)
                self.assert_no_effects(before=before)

    def test_valid_preview_retains_answers_without_saving_models_or_upload(self):
        with patch.object(Response, 'save') as response_save, patch.object(ResponseAttachment, 'save') as attachment_save:
            response = self.client.post(self.url, self.answers(**{
                self.field(self.single): '0',
                self.field(self.upload): self.image_upload(),
            }))
        form = self.assert_preview(response, bound=True, success=True)
        self.assertFalse(form.errors)
        self.assertEqual(form[self.field(self.text)].value(), '  Useful preview feedback  ')
        self.assertEqual(form.cleaned_data[self.field(self.text)], 'Useful preview feedback')
        self.assertEqual(form[self.field(self.single)].value(), '0')
        self.assertEqual(form[self.field(self.multiple)].value(), ['0', '2'])
        self.assertEqual(form.cleaned_data[self.field(self.upload)].name, 'preview.png')
        self.assertContains(response, 'vui lòng chọn lại tệp trước khi kiểm tra tiếp')
        self.assertContains(response, 'Useful preview feedback')
        response_save.assert_not_called()
        attachment_save.assert_not_called()
        self.assert_no_effects()

    def test_invalid_preview_preserves_usable_text_and_choice_answers(self):
        optional = Question.objects.create(
            survey=self.survey, text='Optional response', question_type='text',
            order=9, is_required=False,
        )
        text = '<script>alert("preview")</script> & useful text'
        response = self.client.post(self.url, self.answers(**{
            self.field(self.text): text,
            self.field(optional): 'Still here',
            self.field(self.single): 'invalid-index',
            self.field(self.upload): self.image_upload(),
        }))
        form = self.assert_preview(response, bound=True)
        self.assertIn(self.field(self.single), form.errors)
        self.assertContains(response, 'id="response-errors"')
        self.assertEqual(form[self.field(self.text)].value(), text)
        self.assertEqual(form[self.field(optional)].value(), 'Still here')
        self.assertEqual(form[self.field(self.multiple)].value(), ['0', '2'])
        self.assertContains(response, escape(text))
        self.assertContains(response, 'Still here')
        self.assertNotContains(response, text)
        self.assert_no_effects()

    def test_preview_required_fields_and_whitespace_text_use_response_form_errors(self):
        for question, value in ((self.text, ' \n\t '), (self.single, ''), (self.multiple, [])):
            with self.subTest(question_type=question.question_type):
                response = self.client.post(self.url, self.answers(**{self.field(question): value}))
                form = self.assert_preview(response, bound=True)
                self.assertIn(self.field(question), form.errors)
                self.assertEqual(form.errors.as_data()[self.field(question)][0].code, 'required')
                self.assert_no_effects()

    def test_preview_rejects_tampered_required_and_optional_choice_values(self):
        Question.objects.filter(pk=self.single.pk).update(is_required=False)
        Question.objects.filter(pk=self.multiple.pk).update(is_required=False)
        for question, value in (
            (self.single, '-1'), (self.single, '2'), (self.single, 'Good'),
            (self.multiple, ['0', '999']), (self.multiple, ['-1']),
            (self.multiple, ['not-an-index']),
        ):
            with self.subTest(question_type=question.question_type, value=value):
                form = self.assert_preview(
                    self.client.post(self.url, self.answers(**{self.field(question): value})), bound=True,
                )
                self.assertIn(self.field(question), form.errors)
                self.assertEqual(form.errors.as_data()[self.field(question)][0].code, 'invalid_choice')
                self.assertEqual(form[self.field(self.text)].value(), '  Useful preview feedback  ')
                self.assert_no_effects()

    def test_preview_upload_validates_required_empty_mime_size_and_filename_without_storage(self):
        Question.objects.filter(pk=self.upload.pk).update(is_required=True)
        form = self.assert_preview(self.client.post(self.url, self.answers()), bound=True)
        self.assertEqual(form.errors.as_data()[self.field(self.upload)][0].code, 'required')
        cases = (
            ('empty', lambda: SimpleUploadedFile('empty.png', b'', content_type='image/png'), 'empty'),
            ('mime', lambda: SimpleUploadedFile('notes.txt', b'notes', content_type='text/plain'),
             'invalid_content_type'),
            ('size', lambda: SimpleUploadedFile('large.png', b'x' * (ResponseForm.MAX_UPLOAD_SIZE + 1),
                                               content_type='image/png'), 'file_too_large'),
            ('filename', lambda: self.image_upload('x' * ResponseForm.MAX_FILE_NAME_LENGTH + '.png'),
             'max_length'),
        )
        for name, factory, code in cases:
            with self.subTest(case=name):
                response = self.client.post(self.url, self.answers(**{self.field(self.upload): factory()}))
                form = self.assert_preview(response, bound=True)
                self.assertEqual(form.errors.as_data()[self.field(self.upload)][0].code, code)
                self.assertEqual(form[self.field(self.text)].value(), '  Useful preview feedback  ')
                self.assertEqual(form[self.field(self.single)].value(), '1')
                self.assertEqual(form[self.field(self.multiple)].value(), ['0', '2'])
                self.assert_no_effects()
        valid = self.client.post(self.url, self.answers(**{self.field(self.upload): self.image_upload()}))
        self.assertFalse(self.assert_preview(valid, bound=True, success=True).errors)
        self.assert_no_effects()

    def test_preview_allows_omitted_optional_answers(self):
        self.survey.questions.filter(question_type__in=('text', 'single', 'multiple', 'upload')).update(
            is_required=False,
        )
        form = self.assert_preview(self.client.post(self.url, {}), bound=True, success=True)
        self.assertFalse(form.errors)
        self.assert_no_effects()

    def test_preview_preserves_existing_participation_markers_and_can_repeat(self):
        session = self.client.session
        markers = {
            'anon_session_id': 'existing-participation-device',
            f'survey_access_{self.survey.pk}': True,
            f'survey_done_{self.survey.pk}': True,
            f'survey_response_{self.survey.pk}': 987654,
            'survey_done_987654': True,
        }
        session.update(markers)
        session.save()
        self.assert_preview(self.client.get(self.url), bound=False)
        for _ in range(2):
            self.assert_preview(self.client.post(self.url, self.answers()), bound=True, success=True)
            self.assert_no_effects(markers=markers)

    def test_real_take_draft_stays_closed_even_when_preview_query_parameter_is_sent(self):
        take_url = reverse('surveys:survey_take', args=[self.survey.pk])
        for user in (self.owner, self.editor, self.viewer, self.outsider):
            self.client.force_login(user)
            for method in ('get', 'post'):
                with self.subTest(user=user.username, method=method):
                    response = getattr(self.client, method)(take_url + '?preview=1', self.answers())
                    self.assertEqual(response.status_code, 200)
                    self.assertTrue(response.context['survey_closed'])
                    self.assertFalse(response.context.get('preview_mode'))
                    self.assertNotIn('response_form', response.context)
                    self.assert_no_effects()

    def test_preview_post_still_requires_csrf_token(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        response = client.post(self.url, self.answers())
        self.assertEqual(response.status_code, 403)
        self.assert_no_effects()

    def test_builder_preview_link_points_to_authorized_preview_route(self):
        for user in (self.owner, self.coowner, self.editor):
            self.client.force_login(user)
            with self.subTest(user=user.username):
                response = self.client.get(self.builder_url, follow=True)
                self.assertEqual(response.status_code, 200)
                self.assertTemplateUsed(response, 'surveys/survey_management/survey_builder.html')
                links = _PreviewLinks()
                links.feed(response.content.decode())
                self.assertEqual(links.hrefs.count(self.url), 2)
                self.assert_no_effects()
