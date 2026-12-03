from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError, connection
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from .models import Question, Response, ResponseAttachment, Survey, SurveyCollaborator
from .response_access import (
    ANONYMOUS_RECEIPTS_KEY,
    MAX_ANONYMOUS_RECEIPTS,
    has_anonymous_response_receipt,
    remember_anonymous_response,
)


@override_settings(
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    CLOUDFLARE_TURNSTILE_SITE_KEY='review-test-site-key',
    CLOUDFLARE_TURNSTILE_SECRET_KEY='review-test-secret-key',
)
class SurveyReviewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.owner = users.create_user('review-owner', email='owner@example.com')
        cls.coowner = users.create_user('review-coowner')
        cls.editor = users.create_user('review-editor')
        cls.viewer = users.create_user('review-viewer')
        cls.respondent = users.create_user('review-respondent', email='respondent@example.com')
        cls.outsider = users.create_user('review-outsider')
        cls.staff = users.create_user('review-staff', is_staff=True)
        cls.survey = Survey.objects.create(title='Review survey', creator=cls.owner)
        cls.other_survey = Survey.objects.create(title='Other survey', creator=cls.outsider)
        for user, role in ((cls.coowner, 'owner'), (cls.editor, 'editor'), (cls.viewer, 'viewer')):
            SurveyCollaborator.objects.create(survey=cls.survey, user=user, role=role)
        cls.text = Question.objects.create(
            survey=cls.survey, text='Private text question', question_type='text', order=1,
        )
        cls.single = Question.objects.create(
            survey=cls.survey, text='Private single question', question_type='single',
            options=['First choice', 'Second choice'], order=2,
        )
        cls.multiple = Question.objects.create(
            survey=cls.survey, text='Private multiple question', question_type='multiple',
            options=['Design', 'Research'], order=3,
        )
        cls.upload = Question.objects.create(
            survey=cls.survey, text='Private upload question', question_type='upload',
            is_required=False, order=4,
        )
        for order, kind in enumerate(('section', 'description', 'image', 'video'), 5):
            Question.objects.create(
                survey=cls.survey, text=f'Display block {kind}', question_type=kind, order=order,
            )
        cls.anonymous = Response.objects.create(
            survey=cls.survey, ip_address='192.0.2.20',
            response_data={
                str(cls.text.pk): 'PRIVATE_ANONYMOUS_ANSWER',
                str(cls.single.pk): 'First choice',
                str(cls.multiple.pk): ['Design'],
                str(cls.upload.pk): 'private-photo.png',
            },
        )
        cls.linked = Response.objects.create(
            survey=cls.survey, respondent=cls.respondent, ip_address='192.0.2.20',
            response_data={str(cls.text.pk): 'PRIVATE_ACCOUNT_ANSWER'},
        )
        cls.foreign = Response.objects.create(survey=cls.other_survey, ip_address='192.0.2.20')
        cls.attachment = ResponseAttachment.objects.create(
            response=cls.anonymous, question=cls.upload,
            file='response_uploads/private-review-photo.png',
            original_name='private-photo.png', content_type='image/png',
        )

    def setUp(self):
        self.take_url = reverse('surveys:survey_take', args=[self.survey.pk])
        self.review_url = self.review(self.anonymous)
        self.done_key = f'survey_done_{self.survey.pk}'
        self.latest_key = f'survey_response_{self.survey.pk}'
        self.media_dir = self.enterContext(TemporaryDirectory(prefix='survey-review-'))
        self.enterContext(override_settings(MEDIA_ROOT=self.media_dir))
        self.captcha = self.enterContext(patch('surveys.views.take.requests.post'))
        self.captcha.return_value = Mock(json=Mock(return_value={'success': True}))
        self.email = self.enterContext(patch('surveys.views.take.send_mail'))
        self.storage_save = self.enterContext(patch(
            'django.core.files.storage.FileSystemStorage.save',
            side_effect=AssertionError('Review must not save uploaded files'),
        ))

    def review(self, response):
        return reverse('surveys:survey_review_response', args=[response.pk])

    def set_session(self, client=None, **values):
        client = client or self.client
        session = client.session
        session.update(values)
        session.save()

    def grant_receipt(self, response=None, client=None):
        self.set_session(client, **{ANONYMOUS_RECEIPTS_KEY: [(response or self.anonymous).pk]})

    def payload(self, **extra):
        return {
            f'question_{self.text.pk}': 'New browser response',
            f'question_{self.single.pk}': '0',
            f'question_{self.multiple.pk}': ['0', '1'],
            'cf-turnstile-response': 'test-token',
            **extra,
        }

    def rows(self, response):
        return {item['question'].pk: item for item in response.context['questions_with_answers']}

    def assert_denied(self, response):
        self.assertEqual(response.status_code, 404)
        for private in ('PRIVATE_ANONYMOUS_ANSWER', 'PRIVATE_ACCOUNT_ANSWER',
                        self.text.text, 'private-review-photo.png'):
            self.assertNotContains(response, private, status_code=404)

    def test_same_ip_does_not_authorize_review_or_prevent_fresh_submission(self):
        self.assert_denied(self.client.get(self.review_url, REMOTE_ADDR='192.0.2.20'))
        page = self.client.get(self.take_url, REMOTE_ADDR='192.0.2.20')
        self.assertEqual(page.status_code, 200)
        self.assertFalse(page.context['response_form'].is_bound)
        self.assertNotIn(ANONYMOUS_RECEIPTS_KEY, self.client.session)

        result = self.client.post(self.take_url, self.payload(), REMOTE_ADDR='192.0.2.20')
        saved = Response.objects.latest('pk')
        self.assertRedirects(result, self.review(saved), fetch_redirect_response=False)
        self.assertIsNone(saved.respondent_id)
        self.assertEqual(self.client.session[ANONYMOUS_RECEIPTS_KEY], [saved.pk])
        self.assertIs(self.client.session[self.done_key], True)
        self.assertEqual(self.client.session[self.latest_key], saved.pk)
        self.assert_denied(self.client.get(self.review_url, REMOTE_ADDR='192.0.2.20'))

    def test_two_anonymous_browsers_on_same_ip_have_isolated_receipts(self):
        browsers = (Client(), Client())
        responses = []
        for browser in browsers:
            self.assertEqual(browser.post(
                self.take_url, self.payload(), REMOTE_ADDR='192.0.2.20',
            ).status_code, 302)
            responses.append(Response.objects.latest('pk'))
        self.assertNotEqual(responses[0].pk, responses[1].pk)
        for index, browser in enumerate(browsers):
            self.assertEqual(browser.session[ANONYMOUS_RECEIPTS_KEY], [responses[index].pk])
            self.assertEqual(browser.get(self.review(responses[index])).status_code, 200)
            self.assert_denied(browser.get(self.review(responses[1 - index])))

    def test_receipt_survives_ip_change_and_login_without_granting_result_access(self):
        self.grant_receipt()
        page = self.client.get(self.review_url, REMOTE_ADDR='198.51.100.42')
        self.assertEqual(page.status_code, 200)
        self.assertTrue(page.context['anonymous_receipt'])
        self.assertTrue(page.context['is_own_response'])
        self.assertFalse(page.context['can_view_results'])
        self.client.force_login(self.outsider)
        page = self.client.get(self.review_url, REMOTE_ADDR='203.0.113.15')
        self.assertEqual(page.status_code, 200)
        self.assertTrue(page.context['anonymous_receipt'])
        self.assertFalse(page.context['can_view_results'])
        self.assertEqual(page.context['back_url'], reverse('surveys:survey_detail', args=[self.survey.pk]))
        self.assertTrue(page.context['back_label'])

    def test_account_response_requires_matching_account_despite_receipts_or_ip(self):
        self.set_session(**{
            ANONYMOUS_RECEIPTS_KEY: [self.linked.pk],
            self.done_key: True, self.latest_key: self.linked.pk,
        })
        self.assert_denied(self.client.get(self.review(self.linked), REMOTE_ADDR='192.0.2.20'))
        self.client.force_login(self.outsider)
        self.assert_denied(self.client.get(self.review(self.linked)))
        self.client.force_login(self.respondent)
        page = self.client.get(self.review(self.linked), REMOTE_ADDR='203.0.113.20')
        self.assertEqual(page.status_code, 200)
        self.assertTrue(page.context['is_own_response'])
        self.assertFalse(page.context['anonymous_receipt'])
        self.assertFalse(page.context['can_view_results'])

    def test_exact_legacy_session_authorizes_without_migrating_on_get(self):
        self.set_session(**{self.done_key: True, self.latest_key: self.anonymous.pk})
        before = dict(self.client.session)
        page = self.client.get(self.review_url, REMOTE_ADDR='203.0.113.21')
        self.assertEqual(page.status_code, 200)
        self.assertTrue(page.context['anonymous_receipt'])
        self.assertEqual(dict(self.client.session), before)
        self.assertNotIn(ANONYMOUS_RECEIPTS_KEY, self.client.session)

    def test_malformed_legacy_values_and_foreign_ids_never_authorize(self):
        scenarios = (
            (1, self.anonymous.pk), ('true', self.anonymous.pk), (False, self.anonymous.pk),
            (True, True), (True, False), (True, str(self.anonymous.pk)), (True, 0),
            (True, -1), (True, 2 ** 100), (True, []), (True, {}),
            (True, self.foreign.pk), (True, self.linked.pk),
        )
        for done, latest in scenarios:
            with self.subTest(done=done, latest=latest):
                browser = Client()
                self.set_session(browser, **{self.done_key: done, self.latest_key: latest})
                self.assert_denied(browser.get(self.review_url, REMOTE_ADDR='192.0.2.20'))
        self.set_session(**{self.done_key: True, self.latest_key: self.foreign.pk})
        self.assert_denied(self.client.get(self.review(self.foreign)))

    def test_result_roles_inspect_any_response_even_when_respondent_review_disabled(self):
        Survey.objects.filter(pk=self.survey.pk).update(allow_review_response=False)
        for user in (self.owner, self.coowner, self.editor, self.viewer):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                page = self.client.get(self.review_url)
                self.assertEqual(page.status_code, 200)
                self.assertTrue(page.context['can_view_results'])
                self.assertFalse(page.context['is_own_response'])
                self.assertFalse(page.context['anonymous_receipt'])
                self.assertEqual(page.context['back_url'], reverse('surveys:survey_results', args=[self.survey.pk]))
                self.assertContains(page, page.context['back_url'])
                self.assertNotIn(ANONYMOUS_RECEIPTS_KEY, self.client.session)

    def test_review_disabled_denies_ordinary_account_and_receipt_holders(self):
        Survey.objects.filter(pk=self.survey.pk).update(allow_review_response=False)
        self.grant_receipt()
        self.assert_denied(self.client.get(self.review_url))
        self.client.force_login(self.respondent)
        self.assert_denied(self.client.get(self.review(self.linked)))

    def test_staff_and_collaborator_on_different_survey_cannot_inspect_response(self):
        SurveyCollaborator.objects.create(survey=self.other_survey, user=self.respondent, role='editor')
        for user in (self.staff, self.outsider, self.respondent):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                self.assert_denied(self.client.get(self.review_url, REMOTE_ADDR='192.0.2.20'))

    def test_missing_and_deleted_surveys_are_404_for_all_authorized_readers(self):
        self.grant_receipt()
        Survey.objects.filter(pk=self.survey.pk).update(is_deleted=True)
        self.assert_denied(self.client.get(self.review_url))
        for user in (self.owner, self.editor, self.viewer, self.respondent):
            self.client.force_login(user)
            self.assert_denied(self.client.get(self.review_url))
            self.assert_denied(self.client.get(self.review(self.linked)))
        self.assertEqual(self.client.get(reverse('surveys:survey_review_response', args=[999999])).status_code, 404)

    def test_review_rejects_non_get_methods_without_mutations(self):
        self.grant_receipt()
        before_session = dict(self.client.session)
        before_data = list(Response.objects.values())
        for method in ('post', 'put', 'patch', 'delete', 'head', 'options'):
            with self.subTest(method=method):
                page = getattr(self.client, method)(self.review_url)
                self.assertEqual(page.status_code, 405)
                self.assertIn('GET', page.headers['Allow'])
        self.assertEqual(list(Response.objects.values()), before_data)
        self.assertEqual(dict(self.client.session), before_session)
        self.captcha.assert_not_called()
        self.email.assert_not_called()
        self.storage_save.assert_not_called()

    def test_success_and_all_review_failure_responses_are_never_cached(self):
        cases = [('denied', self.client.get(self.review_url), 404)]
        for response_id in (0, 999999, 2 ** 63, 2 ** 100):
            cases.append((
                f'missing-or-invalid-{response_id}',
                self.client.get(reverse('surveys:survey_review_response', args=[response_id])),
                404,
            ))
        self.grant_receipt()
        cases.append(('allowed', self.client.get(self.review_url), 200))
        cases.append(('unsupported-method', self.client.post(self.review_url), 405))
        Survey.objects.filter(pk=self.survey.pk).update(is_deleted=True)
        cases.append(('deleted', self.client.get(self.review_url), 404))
        for label, page, status in cases:
            with self.subTest(case=label):
                self.assertEqual(page.status_code, status)
                self.assertIn('no-store', page.headers['Cache-Control'])
                self.assertIn('no-cache', page.headers['Cache-Control'])
                if status == 404:
                    self.assert_denied(page)

    def test_review_ignores_current_participation_gates(self):
        now = timezone.now()
        Survey.objects.filter(pk=self.survey.pk).update(
            is_active=False, starts_at=now + timedelta(days=1),
            expires_at=now - timedelta(days=1), max_responses=1,
            password=make_password('closed'), whitelist_emails='nobody@example.com',
        )
        self.grant_receipt()
        self.assertEqual(self.client.get(self.review_url).status_code, 200)
        self.client.force_login(self.respondent)
        self.assertEqual(self.client.get(self.review(self.linked)).status_code, 200)
        self.captcha.assert_not_called()

    def test_get_review_is_read_only_and_does_not_send_email_or_run_captcha(self):
        self.grant_receipt()
        self.set_session(**{'untouched': 'session value'})
        before_session = dict(self.client.session)
        with CaptureQueriesContext(connection) as queries, patch(
            'surveys.views.take.remember_anonymous_response',
        ) as remember:
            page = self.client.get(self.review_url)
        self.assertEqual(page.status_code, 200)
        mutations = [query['sql'] for query in queries if query['sql'].lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE'))]
        self.assertEqual(mutations, [])
        self.assertEqual(dict(self.client.session), before_session)
        remember.assert_not_called()
        self.captcha.assert_not_called()
        self.email.assert_not_called()
        self.storage_save.assert_not_called()

    def test_query_parameters_and_take_get_never_create_receipts(self):
        self.set_session(**{'untouched': 'session value'})
        self.assert_denied(self.client.get(self.review_url, {
            ANONYMOUS_RECEIPTS_KEY: self.anonymous.pk,
            self.done_key: 'true', self.latest_key: self.anonymous.pk,
        }))
        self.assertEqual(self.client.get(self.take_url, REMOTE_ADDR='192.0.2.20').status_code, 200)
        self.assertNotIn(ANONYMOUS_RECEIPTS_KEY, self.client.session)
        self.assertNotIn(self.done_key, self.client.session)
        self.assertNotIn(self.latest_key, self.client.session)

    def test_historical_saved_choices_and_all_answer_text_are_escaped(self):
        text = '<script>privateText()</script>'
        single = '<img src=x onerror=privateSingle()>'
        multiple = '<svg onload=privateMultiple()>'
        title = '<script>privateQuestion()</script>'
        Question.objects.filter(pk=self.text.pk).update(text=title)
        Question.objects.filter(pk__in=[self.single.pk, self.multiple.pk]).update(options=['Changed option'])
        Response.objects.filter(pk=self.anonymous.pk).update(response_data={
            str(self.text.pk): text, str(self.single.pk): single,
            str(self.multiple.pk): ['Removed historical option', multiple],
        })
        self.grant_receipt()
        page = self.client.get(self.review_url)
        rows = self.rows(page)
        self.assertEqual(rows[self.single.pk]['selected_answers'], [single])
        self.assertEqual(rows[self.multiple.pk]['selected_answers'], ['Removed historical option', multiple])
        for value in (text, single, multiple, title):
            self.assertContains(page, escape(value))
            self.assertNotContains(page, value)
        self.assertContains(page, 'Removed historical option')

    def test_missing_answers_have_empty_values_and_exclude_display_blocks(self):
        Response.objects.filter(pk=self.anonymous.pk).update(response_data={})
        ResponseAttachment.objects.filter(response=self.anonymous).delete()
        self.grant_receipt()
        page = self.client.get(self.review_url)
        rows = self.rows(page)
        self.assertEqual(set(rows), {self.text.pk, self.single.pk, self.multiple.pk, self.upload.pk})
        for row in rows.values():
            self.assertEqual(row['answer'], '')
            self.assertFalse(row['is_answered'])
        self.assertEqual(rows[self.single.pk]['selected_answers'], [])
        self.assertEqual(rows[self.multiple.pk]['selected_answers'], [])
        self.assertIsNone(rows[self.upload.pk]['attachment'])

    def test_malformed_top_level_stored_data_renders_without_fake_answers(self):
        ResponseAttachment.objects.filter(response=self.anonymous).delete()
        self.grant_receipt()
        for malformed in ([], ['not a mapping'], 'not a mapping', 4, True):
            with self.subTest(data=malformed):
                Response.objects.filter(pk=self.anonymous.pk).update(response_data=malformed)
                page = self.client.get(self.review_url)
                self.assertEqual(page.status_code, 200)
                self.assertTrue(all(not row['is_answered'] for row in self.rows(page).values()))

    def test_malformed_answer_values_are_ignored_and_multiple_strings_deduplicate(self):
        self.grant_receipt()
        ResponseAttachment.objects.filter(response=self.anonymous).delete()
        Response.objects.filter(pk=self.anonymous.pk).update(response_data={
            str(self.text.pk): {'nested': 'PRIVATE_BAD_TEXT'},
            str(self.single.pk): ['PRIVATE_BAD_SINGLE'],
            str(self.multiple.pk): ['Design', None, {}, 12, True, 'Design', 'Old choice'],
            str(self.upload.pk): ['PRIVATE_BAD_UPLOAD'],
        })
        page = self.client.get(self.review_url)
        rows = self.rows(page)
        self.assertEqual(rows[self.text.pk]['answer'], '')
        self.assertEqual(rows[self.single.pk]['selected_answers'], [])
        self.assertEqual(rows[self.multiple.pk]['selected_answers'], ['Design', 'Old choice'])
        self.assertEqual(rows[self.upload.pk]['answer'], '')
        for private in ('PRIVATE_BAD_TEXT', 'PRIVATE_BAD_SINGLE', 'PRIVATE_BAD_UPLOAD'):
            self.assertNotContains(page, private)
        self.assertContains(page, 'Old choice')

    def test_attachment_links_and_metadata_only_render_for_authorized_review(self):
        self.assert_denied(self.client.get(self.review_url))
        self.grant_receipt()
        for mime, image, video in (('image/png', True, False), ('video/mp4', False, True)):
            with self.subTest(content_type=mime):
                ResponseAttachment.objects.filter(pk=self.attachment.pk).update(content_type=mime)
                page = self.client.get(self.review_url)
                row = self.rows(page)[self.upload.pk]
                self.assertEqual(row['attachment'].pk, self.attachment.pk)
                self.assertEqual(row['is_image'], image)
                self.assertEqual(row['is_video'], video)
                self.assertContains(page, 'response_uploads/private-review-photo.png')
        self.storage_save.assert_not_called()

    def test_anonymous_repeat_submissions_retain_each_review_receipt(self):
        Survey.objects.filter(pk=self.survey.pk).update(one_response_only=False)
        ids = []
        for index in range(3):
            result = self.client.post(self.take_url, self.payload(**{f'question_{self.text.pk}': f'Repeat {index}'}))
            saved = Response.objects.latest('pk')
            self.assertRedirects(result, self.review(saved), fetch_redirect_response=False)
            ids.append(saved.pk)
        self.assertEqual(self.client.session[ANONYMOUS_RECEIPTS_KEY], ids)
        self.assertEqual(self.client.session[self.latest_key], ids[-1])
        self.assertIs(self.client.session[self.done_key], True)
        for response_id in ids:
            self.assertEqual(self.client.get(reverse('surveys:survey_review_response', args=[response_id])).status_code, 200)

    def test_done_flag_blocks_resubmission_even_when_latest_response_is_stale_or_evicted(self):
        before = Response.objects.count()
        scenarios = (None, 999999, True, str(self.anonymous.pk), 2 ** 100, self.foreign.pk, self.linked.pk)
        for latest in scenarios:
            with self.subTest(latest=latest):
                browser = Client()
                self.set_session(browser, **{
                    self.done_key: True, self.latest_key: latest,
                    ANONYMOUS_RECEIPTS_KEY: [self.foreign.pk],
                })
                result = browser.post(self.take_url, self.payload())
                self.assertRedirects(result, reverse('surveys:survey_detail', args=[self.survey.pk]), fetch_redirect_response=False)
                self.assertEqual(Response.objects.count(), before)
        self.captcha.assert_not_called()

    def test_authenticated_owner_and_respondent_can_resubmit_when_limit_disabled(self):
        Survey.objects.filter(pk=self.survey.pk).update(one_response_only=False)
        for user in (self.owner, self.respondent):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                self.grant_receipt()
                before = Response.objects.filter(survey=self.survey, respondent=user).count()
                for _ in range(2):
                    self.assertEqual(self.client.post(self.take_url, self.payload()).status_code, 302)
                self.assertEqual(Response.objects.filter(survey=self.survey, respondent=user).count(), before + 2)
                self.assertEqual(self.client.session[ANONYMOUS_RECEIPTS_KEY], [self.anonymous.pk])
                latest = Response.objects.filter(survey=self.survey, respondent=user).latest('pk')
                self.assertEqual(self.client.session[self.latest_key], latest.pk)
                self.assertIs(self.client.session[self.done_key], True)
        self.captcha.assert_not_called()

    def test_invalid_form_and_captcha_failures_never_grant_receipts(self):
        scenarios = ('invalid-form', 'missing-captcha', 'failed-captcha', 'timeout')
        before = Response.objects.count()
        for scenario in scenarios:
            with self.subTest(scenario=scenario):
                browser = Client()
                self.grant_receipt(client=browser)
                payload = self.payload()
                self.captcha.side_effect = None
                self.captcha.return_value = Mock(json=Mock(return_value={'success': False}))
                if scenario == 'invalid-form':
                    payload[f'question_{self.text.pk}'] = '   '
                elif scenario == 'missing-captcha':
                    payload.pop('cf-turnstile-response')
                elif scenario == 'timeout':
                    self.captcha.side_effect = requests.Timeout()
                with patch('surveys.views.take.remember_anonymous_response') as remember:
                    result = browser.post(self.take_url, payload)
                self.assertEqual(result.status_code, 200)
                self.assertEqual(Response.objects.count(), before)
                self.assertEqual(browser.session[ANONYMOUS_RECEIPTS_KEY], [self.anonymous.pk])
                self.assertNotIn(self.done_key, browser.session)
                self.assertNotIn(self.latest_key, browser.session)
                remember.assert_not_called()

    def test_response_and_attachment_save_failures_do_not_write_receipts(self):
        before_responses = Response.objects.count()
        before_attachments = ResponseAttachment.objects.count()
        for failure in ('response', 'attachment'):
            with self.subTest(failure=failure):
                browser = Client()
                self.grant_receipt(client=browser)
                payload = self.payload()
                if failure == 'attachment':
                    payload[f'question_{self.upload.pk}'] = SimpleUploadedFile(
                        'new-photo.png', b'example image bytes', content_type='image/png',
                    )
                target = 'surveys.views.take.Response.objects.create' if failure == 'response' else 'surveys.views.take.ResponseAttachment.save'
                with self.assertLogs('surveys.views.take', level='ERROR'), patch(
                    target, side_effect=DatabaseError('Simulated write failure'),
                ), patch('surveys.views.take.remember_anonymous_response') as remember:
                    result = browser.post(self.take_url, payload)
                self.assertEqual(result.status_code, 200)
                self.assertTrue(result.context['response_form'].non_field_errors())
                self.assertEqual(Response.objects.count(), before_responses)
                self.assertEqual(ResponseAttachment.objects.count(), before_attachments)
                self.assertEqual(browser.session[ANONYMOUS_RECEIPTS_KEY], [self.anonymous.pk])
                self.assertNotIn(self.done_key, browser.session)
                self.assertNotIn(self.latest_key, browser.session)
                remember.assert_not_called()
        self.assertFalse(any(path.is_file() for path in Path(self.media_dir).rglob('*')))


class AnonymousReceiptHelperTests(TestCase):
    def response(self, pk, respondent_id=None, survey_id=7):
        return SimpleNamespace(pk=pk, respondent_id=respondent_id, survey_id=survey_id)

    def test_receipts_are_capped_distinct_positive_integers_and_most_recent_wins(self):
        request = SimpleNamespace(session={})
        self.assertEqual(MAX_ANONYMOUS_RECEIPTS, 50)
        for response_id in range(1, MAX_ANONYMOUS_RECEIPTS + 3):
            remember_anonymous_response(request, self.response(response_id))
        self.assertEqual(request.session[ANONYMOUS_RECEIPTS_KEY], list(range(3, 53)))
        self.assertFalse(has_anonymous_response_receipt(request, self.response(2)))
        remember_anonymous_response(request, self.response(20))
        self.assertEqual(request.session[ANONYMOUS_RECEIPTS_KEY][-1], 20)
        self.assertEqual(len(request.session[ANONYMOUS_RECEIPTS_KEY]), MAX_ANONYMOUS_RECEIPTS)
        self.assertEqual(len(set(request.session[ANONYMOUS_RECEIPTS_KEY])), MAX_ANONYMOUS_RECEIPTS)

    def test_malformed_receipt_containers_and_ids_do_not_grant_access_or_mutate_on_read(self):
        invalid_ids = (None, True, False, 0, -1, '8', [], {}, 2 ** 100)
        for values in ('8', 8, {'8': True}, None, True, list(invalid_ids)):
            with self.subTest(values=values):
                request = SimpleNamespace(session={ANONYMOUS_RECEIPTS_KEY: values})
                before = request.session.copy()
                self.assertFalse(has_anonymous_response_receipt(request, self.response(8)))
                self.assertEqual(request.session, before)
        for response_id in invalid_ids:
            with self.subTest(response_id=response_id):
                request = SimpleNamespace(session={})
                remember_anonymous_response(request, self.response(response_id))
                self.assertEqual(request.session, {})
        request = SimpleNamespace(session={ANONYMOUS_RECEIPTS_KEY: [True, 0, '8', 9, 9, {}, 2 ** 100]})
        remember_anonymous_response(request, self.response(8))
        self.assertEqual(request.session[ANONYMOUS_RECEIPTS_KEY], [9, 8])

    def test_account_response_never_gets_receipt_or_uses_anonymous_session_grant(self):
        request = SimpleNamespace(session={
            ANONYMOUS_RECEIPTS_KEY: [8], 'survey_done_7': True, 'survey_response_7': 8,
        })
        before = request.session.copy()
        linked = self.response(8, respondent_id=4)
        self.assertFalse(has_anonymous_response_receipt(request, linked))
        remember_anonymous_response(request, linked)
        self.assertEqual(request.session, before)
