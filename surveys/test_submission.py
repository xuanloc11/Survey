from datetime import timedelta
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import requests
from PIL import Image

from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError
from django.db.backends.utils import CursorWrapper
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import Question, Response, ResponseAttachment, Survey


@override_settings(
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    CLOUDFLARE_TURNSTILE_SITE_KEY='test-site-key',
    CLOUDFLARE_TURNSTILE_SECRET_KEY='test-secret-key',
)
class SurveySubmissionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model()
        cls.owner = users.objects.create_user('submission-owner', email='owner@example.com')
        cls.respondent = users.objects.create_user('respondent', email='respondent@example.com')
        cls.survey = Survey.objects.create(creator=cls.owner, title='Customer feedback')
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
        cls.section = Question.objects.create(
            survey=cls.survey, text='More details', question_type='section', order=5,
        )

    def setUp(self):
        self.client.force_login(self.respondent)
        self.url = reverse('surveys:survey_take', args=[self.survey.pk])
        self.media_dir = TemporaryDirectory(prefix='survey-submission-')
        self.addCleanup(self.media_dir.cleanup)
        media_override = override_settings(MEDIA_ROOT=self.media_dir.name)
        media_override.enable()
        self.addCleanup(media_override.disable)
        # An accidental real captcha request must fail the test immediately.
        captcha_patch = patch('surveys.views.take.requests.post')
        self.captcha = captcha_patch.start()
        self.captcha.side_effect = AssertionError('Unexpected captcha request')
        self.addCleanup(captcha_patch.stop)

    def field(self, question):
        return f'question_{question.pk}'

    def answers(self, **extra):
        return {
            self.field(self.text): '  Useful feedback  ',
            self.field(self.single): '0',
            self.field(self.multiple): ['0', '2'],
            **extra,
        }

    def image_upload(self, name='screenshot.png'):
        output = BytesIO()
        Image.new('RGB', (2, 2), 'blue').save(output, format='PNG')
        return SimpleUploadedFile(name, output.getvalue(), content_type='image/png')

    def assert_no_submission(self):
        self.assertFalse(Response.objects.filter(survey=self.survey).exists())
        self.assertFalse(ResponseAttachment.objects.exists())
        self.assertFalse(self.client.session.get(f'survey_done_{self.survey.pk}'))
        self.assertNotIn(f'survey_response_{self.survey.pk}', self.client.session)
        self.assertFalse(any(path.is_file() for path in Path(self.media_dir.name).rglob('*')))

    def test_get_renders_unbound_form_with_fields_only_for_answerable_questions(self):
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        form = response.context['response_form']
        self.assertFalse(form.is_bound)
        self.assertFalse(form.errors)
        self.assertEqual(set(form.fields), {
            self.field(question) for question in (self.text, self.single, self.multiple, self.upload)
        })
        questions = {question.pk: question for question in response.context['questions']}
        self.assertEqual(questions[self.text.pk].answer_field.name, self.field(self.text))
        self.assert_no_submission()

    def test_valid_answers_save_labels_and_upload_with_existing_json_shape(self):
        response = self.client.post(self.url, self.answers(**{
            self.field(self.upload): self.image_upload(),
        }))

        saved = Response.objects.get(survey=self.survey)
        self.assertEqual(saved.respondent, self.respondent)
        self.assertEqual(saved.response_data, {
            str(self.text.pk): 'Useful feedback',
            str(self.single.pk): 'Good',
            str(self.multiple.pk): ['Design', 'Engineering'],
            str(self.upload.pk): 'screenshot.png',
        })
        attachment = ResponseAttachment.objects.get(response=saved, question=self.upload)
        self.assertEqual(attachment.original_name, 'screenshot.png')
        self.assertEqual(attachment.content_type, 'image/png')
        self.assertTrue(attachment.file.storage.exists(attachment.file.name))
        self.assertRedirects(
            response, reverse('surveys:survey_review_response', args=[saved.pk]),
            fetch_redirect_response=False,
        )
        self.assertTrue(self.client.session[f'survey_done_{self.survey.pk}'])
        self.assertEqual(self.client.session[f'survey_response_{self.survey.pk}'], saved.pk)
        self.captcha.assert_not_called()

    def test_creator_can_submit_valid_answers(self):
        self.client.force_login(self.owner)
        response = self.client.post(self.url, self.answers())

        self.assertEqual(response.status_code, 302)
        self.assertEqual(Response.objects.get(survey=self.survey).respondent, self.owner)

    def test_required_whitespace_and_missing_answers_are_rejected(self):
        for question, value in (
            (self.text, ' \n\t '), (self.single, ''), (self.multiple, []),
        ):
            with self.subTest(question=question.question_type):
                response = self.client.post(self.url, self.answers(**{self.field(question): value}))
                self.assertEqual(response.status_code, 200)
                self.assertIn(self.field(question), response.context['response_form'].errors)
                self.assert_no_submission()

    def test_invalid_choice_indices_reject_entire_response(self):
        for question, value in (
            (self.single, '-1'), (self.single, '2'), (self.single, 'Good'),
            (self.multiple, ['0', '999']), (self.multiple, ['-1']),
            (self.multiple, ['not-an-index']),
        ):
            with self.subTest(question=question.question_type, value=value):
                response = self.client.post(self.url, self.answers(**{self.field(question): value}))
                self.assertEqual(response.status_code, 200)
                self.assertIn(self.field(question), response.context['response_form'].errors)
                self.assert_no_submission()

    def test_optional_choice_still_rejects_tampered_value(self):
        optional = Question.objects.create(
            survey=self.survey, text='Optional preference', question_type='single',
            options=['Option'], is_required=False,
        )
        response = self.client.post(self.url, self.answers(**{self.field(optional): '999'}))

        self.assertEqual(response.status_code, 200)
        self.assertIn(self.field(optional), response.context['response_form'].errors)
        self.assert_no_submission()

    def test_optional_answers_can_be_omitted(self):
        Question.objects.filter(survey=self.survey).update(is_required=False)
        response = self.client.post(self.url, {})

        self.assertEqual(response.status_code, 302)
        self.assertEqual(Response.objects.get(survey=self.survey).response_data, {})
        self.assertFalse(ResponseAttachment.objects.exists())

    def test_validation_errors_preserve_entered_text_and_valid_selections(self):
        required_extra = Question.objects.create(
            survey=self.survey, text='Required explanation', question_type='text',
        )
        response = self.client.post(self.url, self.answers(**{
            self.field(self.text): '<script>Keep this text</script>',
        }))

        form = response.context['response_form']
        self.assertTrue(form.is_bound)
        self.assertIn(self.field(required_extra), form.errors)
        self.assertEqual(form[self.field(self.text)].value(), '<script>Keep this text</script>')
        self.assertEqual(form[self.field(self.single)].value(), '0')
        self.assertEqual(form[self.field(self.multiple)].value(), ['0', '2'])
        self.assertContains(response, '&lt;script&gt;Keep this text&lt;/script&gt;')
        self.assertNotContains(response, '<script>Keep this text</script>')
        self.assert_no_submission()

    def test_required_upload_must_be_present(self):
        self.upload.is_required = True
        self.upload.save(update_fields=['is_required'])
        response = self.client.post(self.url, self.answers())

        self.assertEqual(response.status_code, 200)
        self.assertIn(self.field(self.upload), response.context['response_form'].errors)
        self.assert_no_submission()

    def test_invalid_uploads_do_not_persist_any_data_or_files(self):
        uploads = (
            ('empty', SimpleUploadedFile('empty.png', b'', content_type='image/png')),
            ('wrong-type', SimpleUploadedFile('document.pdf', b'%PDF-1.7', content_type='application/pdf')),
            ('too-large', SimpleUploadedFile('large.png', b'x' * (20 * 1024 * 1024 + 1), content_type='image/png')),
        )
        for label, uploaded in uploads:
            with self.subTest(upload=label):
                response = self.client.post(self.url, self.answers(**{self.field(self.upload): uploaded}))
                self.assertEqual(response.status_code, 200)
                self.assertIn(self.field(self.upload), response.context['response_form'].errors)
                self.assert_no_submission()

    def test_valid_upload_with_invalid_answer_leaves_no_attachment(self):
        response = self.client.post(self.url, self.answers(**{
            self.field(self.single): '999', self.field(self.upload): self.image_upload(),
        }))

        self.assertEqual(response.status_code, 200)
        self.assertIn(self.field(self.single), response.context['response_form'].errors)
        self.assert_no_submission()

    def test_attachment_storage_failure_rolls_back_response(self):
        storage = ResponseAttachment._meta.get_field('file').storage
        with self.assertLogs('surveys.views.take', level='ERROR'), patch.object(
            storage, 'save', side_effect=OSError('Storage unavailable'),
        ):
            response = self.client.post(self.url, self.answers(**{
                self.field(self.upload): self.image_upload(),
            }))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['response_form'].non_field_errors())
        self.assert_no_submission()

    def test_later_attachment_failure_cleans_up_earlier_file(self):
        second_upload = Question.objects.create(
            survey=self.survey, text='Second screenshot', question_type='upload', order=6,
        )
        original_save = ResponseAttachment.save
        saves = 0

        def failing_second_save(attachment, *args, **kwargs):
            nonlocal saves
            saves += 1
            if saves == 2:
                raise OSError('Second file failed')
            return original_save(attachment, *args, **kwargs)

        with self.assertLogs('surveys.views.take', level='ERROR'), patch.object(
            ResponseAttachment, 'save', failing_second_save,
        ):
            response = self.client.post(self.url, self.answers(**{
                self.field(self.upload): self.image_upload('first.png'),
                self.field(second_upload): self.image_upload('second.png'),
            }))

        self.assertEqual(saves, 2)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['response_form'].non_field_errors())
        self.assert_no_submission()

    def test_captcha_missing_failure_and_timeout_preserve_anonymous_answers(self):
        self.client.logout()
        for outcome in ('missing', 'failure', 'timeout'):
            with self.subTest(outcome=outcome):
                self.captcha.reset_mock()
                self.captcha.side_effect = requests.Timeout() if outcome == 'timeout' else None
                self.captcha.return_value = Mock(json=Mock(return_value={'success': False}))
                payload = self.answers()
                if outcome != 'missing':
                    payload['cf-turnstile-response'] = 'captcha-test-token'
                response = self.client.post(self.url, payload)
                self.assertEqual(response.status_code, 200)
                form = response.context['response_form']
                self.assertTrue(form.is_bound)
                self.assertTrue(response.context['captcha_error'])
                self.assertContains(response, response.context['captcha_error'])
                self.assertEqual(form[self.field(self.text)].value(), '  Useful feedback  ')
                self.assertEqual(form[self.field(self.single)].value(), '0')
                self.assertEqual(form[self.field(self.multiple)].value(), ['0', '2'])
                if outcome == 'missing':
                    self.captcha.assert_not_called()
                else:
                    self.captcha.assert_called_once()
                    self.assertIn('timeout', self.captcha.call_args.kwargs)
                self.assert_no_submission()

    def test_successful_captcha_allows_anonymous_submission(self):
        self.client.logout()
        self.captcha.side_effect = None
        self.captcha.return_value = Mock(json=Mock(return_value={'success': True}))
        response = self.client.post(self.url, self.answers(**{
            'cf-turnstile-response': 'captcha-test-token',
        }))

        self.assertEqual(response.status_code, 302)
        saved = Response.objects.get(survey=self.survey)
        self.assertIsNone(saved.respondent)
        self.assertEqual(saved.response_data[str(self.single.pk)], 'Good')
        self.captcha.assert_called_once()

    def test_malformed_captcha_response_preserves_answers_and_allows_retry(self):
        self.client.logout()
        self.captcha.side_effect = None
        payload = self.answers(**{'cf-turnstile-response': 'captcha-test-token'})
        for json_response in (
            Mock(return_value=['unexpected', 'response']),
            Mock(side_effect=ValueError('Invalid JSON')),
        ):
            with self.subTest(json_response=json_response):
                self.captcha.return_value = Mock(json=json_response)
                response = self.client.post(self.url, payload)

                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.context['captcha_error'])
                form = response.context['response_form']
                self.assertTrue(form.is_bound)
                self.assertEqual(form[self.field(self.text)].value(), payload[self.field(self.text)])
                self.assertEqual(form[self.field(self.single)].value(), '0')
                self.assertEqual(form[self.field(self.multiple)].value(), ['0', '2'])
                self.assert_no_submission()

        self.captcha.return_value = Mock(json=Mock(return_value={'success': True}))
        response = self.client.post(self.url, payload)
        saved = Response.objects.get(survey=self.survey)
        self.assertRedirects(
            response, reverse('surveys:survey_review_response', args=[saved.pk]),
            fetch_redirect_response=False,
        )
        self.assertIsNone(saved.respondent)
        self.assertTrue(self.client.session[f'survey_done_{self.survey.pk}'])

    def test_attachment_insert_failure_removes_stored_file_and_allows_retry(self):
        original_execute = CursorWrapper.execute
        stored_paths = []

        def fail_attachment_insert(cursor, sql, params=None):
            if sql.startswith(f'INSERT INTO "{ResponseAttachment._meta.db_table}"'):
                stored_paths.extend(
                    path for path in Path(self.media_dir.name).rglob('*') if path.is_file()
                )
                self.assertEqual(len(stored_paths), 1)
                raise DatabaseError('Attachment insert failed after upload')
            return original_execute(cursor, sql, params)

        with self.assertLogs('surveys.views.take', level='ERROR'), patch.object(
            CursorWrapper, 'execute', fail_attachment_insert,
        ):
            response = self.client.post(self.url, self.answers(**{
                self.field(self.upload): self.image_upload('retry.png'),
            }))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['response_form'].non_field_errors())
        self.assertEqual(len(stored_paths), 1)
        self.assertFalse(stored_paths[0].exists())
        self.assert_no_submission()

        response = self.client.post(self.url, self.answers(**{
            self.field(self.upload): self.image_upload('retry.png'),
        }))
        saved = Response.objects.get(survey=self.survey)
        self.assertEqual(response.status_code, 302)
        attachment = ResponseAttachment.objects.get(response=saved)
        self.assertTrue(attachment.file.storage.exists(attachment.file.name))
        self.assertTrue(self.client.session[f'survey_done_{self.survey.pk}'])

    def test_completion_routing_respects_review_and_email_settings(self):
        scenarios = (
            (True, True, 'surveys:survey_review_response', False),
            (False, True, 'surveys:survey_thankyou', True),
            (False, False, 'surveys:survey_thankyou', False),
        )
        with patch('surveys.views.take.send_mail', return_value=1) as send_mail:
            for review, confirmation, destination, sends_email in scenarios:
                with self.subTest(review=review, confirmation=confirmation):
                    send_mail.reset_mock()
                    Survey.objects.filter(pk=self.survey.pk).update(
                        allow_review_response=review, send_confirmation_email=confirmation,
                        one_response_only=False,
                    )
                    response = self.client.post(self.url, self.answers())
                    saved = Response.objects.filter(survey=self.survey).latest('pk')
                    target_pk = saved.pk if review else self.survey.pk
                    self.assertRedirects(
                        response, reverse(destination, args=[target_pk]),
                        fetch_redirect_response=False,
                    )
                    if sends_email:
                        send_mail.assert_called_once()
                        self.assertEqual(
                            send_mail.call_args.kwargs['recipient_list'], [self.respondent.email],
                        )
                        self.assertIn(self.survey.title, send_mail.call_args.kwargs['subject'])
                        self.assertTrue(send_mail.call_args.kwargs['html_message'])
                    else:
                        send_mail.assert_not_called()
        self.assertEqual(Response.objects.filter(survey=self.survey).count(), len(scenarios))

    def test_closed_deleted_future_and_expired_surveys_reject_post(self):
        now = timezone.now()
        for fields in (
            {'is_active': False}, {'is_deleted': True},
            {'starts_at': now + timedelta(days=1)}, {'expires_at': now - timedelta(days=1)},
        ):
            with self.subTest(fields=fields):
                Survey.objects.filter(pk=self.survey.pk).update(
                    is_active=True, is_deleted=False, starts_at=None, expires_at=None,
                )
                Survey.objects.filter(pk=self.survey.pk).update(**fields)
                response = self.client.post(self.url, self.answers())
                self.assertIn(response.status_code, (200, 302))
                self.assert_no_submission()

    def test_password_and_whitelist_checks_still_block_submission(self):
        self.survey.password = make_password('survey-password')
        self.survey.save(update_fields=['password'])
        response = self.client.post(self.url, self.answers())
        self.assertTrue(response.context['need_password'])
        self.assert_no_submission()

        self.survey.password = ''
        self.survey.whitelist_emails = 'allowed@example.com'
        self.survey.save(update_fields=['password', 'whitelist_emails'])
        response = self.client.post(self.url, self.answers())
        self.assertEqual(response.status_code, 302)
        self.assert_no_submission()

    def test_one_response_limit_is_preserved(self):
        first = self.client.post(self.url, self.answers())
        self.assertEqual(first.status_code, 302)
        second = self.client.post(self.url, self.answers())
        self.assertEqual(second.status_code, 302)
        self.assertEqual(Response.objects.filter(survey=self.survey).count(), 1)
