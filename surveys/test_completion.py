from datetime import timedelta
from unittest.mock import Mock, patch

import requests

from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.db import DatabaseError, connection
from django.template.loader import render_to_string
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from .models import Question, Response, ResponseAttachment, Survey, SurveyCollaborator
from .response_access import ANONYMOUS_RECEIPTS_KEY


@override_settings(
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    CLOUDFLARE_TURNSTILE_SITE_KEY='completion-test-site-key',
    CLOUDFLARE_TURNSTILE_SECRET_KEY='completion-test-secret-key',
)
class SurveyCompletionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.owner = users.create_user('completion-owner', email='owner@example.com')
        cls.coowner = users.create_user('completion-coowner')
        cls.editor = users.create_user('completion-editor')
        cls.viewer = users.create_user('completion-viewer')
        cls.respondent = users.create_user('completion-respondent', email='before@example.com')
        cls.without_email = users.create_user('completion-no-email', email='')
        cls.previous_user = users.create_user('completion-previous', email='previous@example.com')
        cls.outsider = users.create_user('completion-outsider')
        cls.staff = users.create_user('completion-staff', is_staff=True)
        cls.survey = Survey.objects.create(
            creator=cls.owner, title='PRIVATE_COMPLETION_TITLE',
            description='PRIVATE_COMPLETION_DESCRIPTION', allow_review_response=False,
        )
        cls.other_survey = Survey.objects.create(creator=cls.owner, title='Other survey')
        for user, role in ((cls.coowner, 'owner'), (cls.editor, 'editor'), (cls.viewer, 'viewer')):
            SurveyCollaborator.objects.create(survey=cls.survey, user=user, role=role)
        cls.question = Question.objects.create(
            survey=cls.survey, text='PRIVATE_QUESTION_TITLE', question_type='text', order=1,
        )
        cls.anonymous = Response.objects.create(
            survey=cls.survey, ip_address='192.0.2.30',
            response_data={str(cls.question.pk): 'PRIVATE_ANONYMOUS_ANSWER'},
        )
        cls.linked = Response.objects.create(
            survey=cls.survey, respondent=cls.previous_user, ip_address='192.0.2.30',
            response_data={str(cls.question.pk): 'PRIVATE_ACCOUNT_ANSWER'},
        )
        cls.foreign = Response.objects.create(survey=cls.other_survey, respondent=cls.respondent)
        ResponseAttachment.objects.create(
            response=cls.anonymous, question=cls.question,
            file='response_uploads/PRIVATE_COMPLETION_FILE.png', original_name='private.png',
        )

    def setUp(self):
        self.take_url = reverse('surveys:survey_take', args=[self.survey.pk])
        self.url = reverse('surveys:survey_thankyou', args=[self.survey.pk])
        self.latest_key = f'survey_response_{self.survey.pk}'
        self.done_key = f'survey_done_{self.survey.pk}'
        self.confirmation_key = f'survey_confirmation_email_{self.survey.pk}'
        self.captcha = self.enterContext(patch('surveys.views.take.requests.post'))
        self.captcha.return_value = Mock(json=Mock(return_value={'success': True}))
        self.email = self.enterContext(patch('surveys.views.take.send_mail', return_value=1))

    def set_session(self, client=None, **values):
        session = (client or self.client).session
        session.update(values)
        session.save()

    def grant_anonymous(self, client=None, response=None, legacy=False):
        response = response or self.anonymous
        values = {self.latest_key: response.pk}
        if legacy:
            values[self.done_key] = True
        else:
            values[ANONYMOUS_RECEIPTS_KEY] = [response.pk]
        self.set_session(client, **values)

    def payload(self):
        return {f'question_{self.question.pk}': 'Saved submission', 'cf-turnstile-response': 'test-token'}

    def submit(self, client=None):
        client = client or self.client
        result = client.post(self.take_url, self.payload(), REMOTE_ADDR='192.0.2.30')
        saved = Response.objects.filter(survey=self.survey).latest('pk')
        return result, saved

    def confirmation(self, saved, status, recipient=''):
        return {'response_id': saved.pk, 'status': status, 'recipient': recipient}

    def assert_no_answers(self, page):
        for private in ('PRIVATE_ANONYMOUS_ANSWER', 'PRIVATE_ACCOUNT_ANSWER',
                        'PRIVATE_QUESTION_TITLE', 'PRIVATE_COMPLETION_FILE.png', 'Saved submission'):
            self.assertNotContains(page, private, status_code=page.status_code)

    def assert_denied(self, page):
        self.assertEqual(page.status_code, 404)
        self.assertNotContains(page, self.survey.title, status_code=404)
        self.assertNotContains(page, self.survey.description, status_code=404)
        self.assert_no_answers(page)

    def test_review_enabled_routes_to_review_without_email_for_accounts_or_anonymous(self):
        Survey.objects.filter(pk=self.survey.pk).update(
            allow_review_response=True, send_confirmation_email=True, one_response_only=False,
        )
        for user in (None, self.respondent, self.without_email):
            with self.subTest(user=user):
                browser = Client()
                if user:
                    browser.force_login(user)
                result, saved = self.submit(browser)
                self.assertRedirects(result, reverse('surveys:survey_review_response', args=[saved.pk]), fetch_redirect_response=False)
                self.assertEqual(browser.session[self.confirmation_key], self.confirmation(saved, 'not_requested'))
        self.email.assert_not_called()

    def test_review_disabled_always_routes_to_completion_for_all_email_scenarios(self):
        Survey.objects.filter(pk=self.survey.pk).update(one_response_only=False)
        for requested in (False, True):
            Survey.objects.filter(pk=self.survey.pk).update(send_confirmation_email=requested)
            for user in (None, self.respondent, self.without_email):
                with self.subTest(requested=requested, user=user):
                    self.email.reset_mock()
                    browser = Client()
                    if user:
                        browser.force_login(user)
                    result, saved = self.submit(browser)
                    self.assertRedirects(result, self.url, fetch_redirect_response=False)
                    expected = 'not_requested' if not requested else ('sent' if user and user.email else 'no_email')
                    recipient = self.respondent.email if expected == 'sent' else ''
                    self.assertEqual(browser.session[self.confirmation_key], self.confirmation(saved, expected, recipient))
                    page = browser.get(self.url)
                    self.assertEqual(page.status_code, 200)
                    self.assertEqual(page.context['response'].pk, saved.pk)
                    self.assertEqual(page.context['confirmation_email_status'], expected)
                    self.assert_no_answers(page)
                    self.assertEqual(self.email.call_count, int(expected == 'sent'))

    def test_successful_email_records_actual_recipient_and_saved_submission_time(self):
        self.client.force_login(self.respondent)
        Survey.objects.filter(pk=self.survey.pk).update(send_confirmation_email=True)
        get_user_model().objects.filter(pk=self.respondent.pk).update(email='  actual@example.com  ')
        before = Response.objects.count()

        def accept_email(**kwargs):
            self.assertEqual(Response.objects.count(), before + 1)
            self.assertEqual(kwargs['recipient_list'], ['actual@example.com'])
            get_user_model().objects.filter(pk=self.respondent.pk).update(email='changed@example.com')
            return 1

        self.email.side_effect = accept_email
        with patch('django.template.loader.render_to_string', wraps=render_to_string) as render_email:
            result, saved = self.submit()
        self.assertRedirects(result, self.url, fetch_redirect_response=False)
        self.email.assert_called_once()
        self.assertIs(self.email.call_args.kwargs['fail_silently'], False)
        self.assertTrue(self.email.call_args.kwargs['html_message'])
        email_context = render_email.call_args.args[1]
        self.assertEqual(email_context['completion_time'], saved.submitted_at)
        self.assertEqual(email_context['user_email'], 'actual@example.com')
        self.assertEqual(self.client.session[self.confirmation_key], self.confirmation(saved, 'sent', 'actual@example.com'))
        page = self.client.get(self.url)
        self.assertEqual(page.context['confirmation_email_recipient'], 'actual@example.com')

    def test_zero_or_non_one_delivery_result_records_failed_without_recipient(self):
        self.client.force_login(self.respondent)
        Survey.objects.filter(pk=self.survey.pk).update(send_confirmation_email=True, one_response_only=False)
        for delivery_result in (0, 2, None):
            with self.subTest(delivery_result=delivery_result):
                self.email.return_value = delivery_result
                result, saved = self.submit()
                self.assertRedirects(result, self.url, fetch_redirect_response=False)
                self.assertEqual(self.client.session[self.confirmation_key], self.confirmation(saved, 'failed'))
                self.assertIs(self.email.call_args.kwargs['fail_silently'], False)
                page = self.client.get(self.url)
                self.assertEqual(page.context['confirmation_email_status'], 'failed')
                self.assertEqual(page.context['confirmation_email_recipient'], '')

    def test_email_exception_preserves_saved_response_and_records_failed(self):
        self.client.force_login(self.respondent)
        Survey.objects.filter(pk=self.survey.pk).update(send_confirmation_email=True)
        self.email.side_effect = RuntimeError('Simulated delivery failure')
        with self.assertLogs('surveys.views.take', level='WARNING'):
            result, saved = self.submit()
        self.assertRedirects(result, self.url, fetch_redirect_response=False)
        self.assertEqual(saved.respondent_id, self.respondent.pk)
        self.assertEqual(saved.response_data, {str(self.question.pk): 'Saved submission'})
        self.assertEqual(self.client.session[self.confirmation_key], self.confirmation(saved, 'failed'))
        self.assertIs(self.client.session[self.done_key], True)
        self.assertEqual(self.client.session[self.latest_key], saved.pk)

    def test_email_template_failure_records_failed_without_attempting_delivery(self):
        self.client.force_login(self.respondent)
        Survey.objects.filter(pk=self.survey.pk).update(send_confirmation_email=True)
        with self.assertLogs('surveys.views.take', level='WARNING'), patch(
            'django.template.loader.render_to_string', side_effect=RuntimeError('Template unavailable'),
        ):
            result, saved = self.submit()
        self.assertRedirects(result, self.url, fetch_redirect_response=False)
        self.assertEqual(self.client.session[self.confirmation_key], self.confirmation(saved, 'failed'))
        self.email.assert_not_called()

    def test_whitespace_only_account_email_is_no_email_and_never_sent(self):
        self.client.force_login(self.respondent)
        get_user_model().objects.filter(pk=self.respondent.pk).update(email='   ')
        Survey.objects.filter(pk=self.survey.pk).update(send_confirmation_email=True)
        _, saved = self.submit()
        self.assertEqual(self.client.session[self.confirmation_key], self.confirmation(saved, 'no_email'))
        self.email.assert_not_called()

    def test_invalid_form_captcha_or_save_failure_does_not_overwrite_confirmation(self):
        before = Response.objects.count()
        prior = self.confirmation(self.anonymous, 'not_requested')
        for failure in ('form', 'missing-captcha', 'captcha-failed', 'captcha-timeout', 'save'):
            with self.subTest(failure=failure):
                browser = Client()
                self.set_session(browser, **{self.confirmation_key: prior})
                data = self.payload()
                self.captcha.side_effect = None
                self.captcha.return_value = Mock(json=Mock(return_value={'success': True}))
                if failure == 'form':
                    data[f'question_{self.question.pk}'] = '  '
                elif failure == 'missing-captcha':
                    data.pop('cf-turnstile-response')
                elif failure == 'captcha-failed':
                    self.captcha.return_value = Mock(json=Mock(return_value={'success': False}))
                elif failure == 'captcha-timeout':
                    self.captcha.side_effect = requests.Timeout()
                if failure == 'save':
                    with self.assertLogs('surveys.views.take', level='ERROR'), patch(
                        'surveys.views.take._save_survey_response', side_effect=DatabaseError('Write failed'),
                    ):
                        result = browser.post(self.take_url, data)
                else:
                    result = browser.post(self.take_url, data)
                self.assertEqual(result.status_code, 200)
                self.assertEqual(Response.objects.count(), before)
                self.assertEqual(browser.session[self.confirmation_key], prior)
                self.assertNotIn(self.done_key, browser.session)
                self.assertNotIn(self.latest_key, browser.session)
        self.email.assert_not_called()

    def test_take_get_does_not_create_confirmation_metadata(self):
        self.assertEqual(self.client.get(self.take_url).status_code, 200)
        self.assertNotIn(self.confirmation_key, self.client.session)
        self.email.assert_not_called()
        self.captcha.assert_not_called()

    def test_blocked_repeat_post_and_get_never_resend_or_rewrite_confirmation(self):
        Survey.objects.filter(pk=self.survey.pk).update(send_confirmation_email=True)
        for user in (self.respondent, None):
            with self.subTest(user=user):
                self.email.reset_mock()
                self.captcha.reset_mock()
                browser = Client()
                if user:
                    browser.force_login(user)
                _, saved = self.submit(browser)
                confirmation = browser.session[self.confirmation_key]
                before = Response.objects.count()
                calls = self.email.call_count
                captcha_calls = self.captcha.call_count
                for _ in range(2):
                    self.assertEqual(browser.get(self.url).status_code, 200)
                    self.assertRedirects(browser.get(self.take_url), self.url, fetch_redirect_response=False)
                    self.assertRedirects(browser.post(self.take_url, self.payload()), self.url, fetch_redirect_response=False)
                self.assertEqual(Response.objects.count(), before)
                self.assertEqual(self.email.call_count, calls)
                self.assertEqual(self.captcha.call_count, captcha_calls)
                self.assertEqual(browser.session[self.confirmation_key], confirmation)
                self.assertEqual(browser.session[self.latest_key], saved.pk)

    def test_anonymous_receipt_and_latest_marker_allow_completion_after_ip_change(self):
        self.grant_anonymous()
        page = self.client.get(self.url, REMOTE_ADDR='203.0.113.70')
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context['response'].pk, self.anonymous.pk)
        self.assertEqual(page.context['completion_time'], self.anonymous.submitted_at)
        self.assertEqual(page.context['confirmation_email_status'], 'unknown')
        self.assert_no_answers(page)

    def test_matching_account_marker_is_valid_without_done_or_receipt(self):
        self.client.force_login(self.previous_user)
        self.set_session(**{self.latest_key: self.linked.pk})
        page = self.client.get(self.url)
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context['response'].pk, self.linked.pk)
        self.assertNotIn(ANONYMOUS_RECEIPTS_KEY, self.client.session)

    def test_exact_legacy_anonymous_markers_allow_completion_without_get_migration(self):
        self.grant_anonymous(legacy=True)
        before = dict(self.client.session)
        page = self.client.get(self.url, REMOTE_ADDR='203.0.113.71')
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context['response'].pk, self.anonymous.pk)
        self.assertEqual(dict(self.client.session), before)
        self.assertNotIn(ANONYMOUS_RECEIPTS_KEY, self.client.session)
        self.assertNotIn(self.confirmation_key, self.client.session)

    def test_anonymous_receipt_without_valid_latest_marker_does_not_use_ip_or_guess(self):
        for marker in (None, 0, True, str(self.anonymous.pk), 2 ** 100, self.foreign.pk, self.linked.pk):
            with self.subTest(marker=marker):
                browser = Client()
                self.set_session(browser, **{
                    ANONYMOUS_RECEIPTS_KEY: [self.anonymous.pk, self.linked.pk, self.foreign.pk],
                    self.latest_key: marker,
                })
                self.assert_denied(browser.get(self.url, REMOTE_ADDR='192.0.2.30'))
        self.assert_denied(Client().get(self.url, REMOTE_ADDR='192.0.2.30'))

    def test_malformed_legacy_done_values_and_account_ids_do_not_authorize_anonymous(self):
        for done, response_id in ((1, self.anonymous.pk), ('true', self.anonymous.pk),
                                  (False, self.anonymous.pk), (True, self.linked.pk),
                                  (True, self.foreign.pk), (True, True), (True, 2 ** 100)):
            with self.subTest(done=done, response_id=response_id):
                browser = Client()
                self.set_session(browser, **{self.done_key: done, self.latest_key: response_id})
                self.assert_denied(browser.get(self.url))

    def test_roles_and_staff_without_their_own_response_cannot_open_completion(self):
        for user in (self.owner, self.coowner, self.editor, self.viewer, self.staff, self.outsider):
            with self.subTest(user=user.username):
                browser = Client()
                browser.force_login(user)
                self.set_session(browser, **{
                    self.done_key: True, self.latest_key: self.linked.pk,
                    ANONYMOUS_RECEIPTS_KEY: [self.linked.pk],
                    self.confirmation_key: self.confirmation(self.linked, 'sent', 'private@example.com'),
                })
                self.assert_denied(browser.get(self.url))

    def test_authenticated_fallback_selects_latest_own_row_with_pk_tiebreak(self):
        own = [Response.objects.create(survey=self.survey, respondent=self.respondent) for _ in range(2)]
        tied = timezone.now() - timedelta(days=3)
        Response.objects.filter(pk__in=[row.pk for row in own]).update(submitted_at=tied)
        Response.objects.filter(pk=self.linked.pk).update(submitted_at=timezone.now())
        for marker in (None, self.linked.pk, self.foreign.pk, True, '1', 0, 2 ** 100):
            with self.subTest(marker=marker):
                browser = Client()
                browser.force_login(self.respondent)
                self.set_session(browser, **{self.latest_key: marker})
                page = browser.get(self.url)
                self.assertEqual(page.status_code, 200)
                self.assertEqual(page.context['response'].pk, own[-1].pk)
                self.assertEqual(page.context['confirmation_email_status'], 'unknown')

    def test_valid_older_same_account_marker_takes_precedence_over_latest_fallback(self):
        newer = Response.objects.create(survey=self.survey, respondent=self.previous_user)
        self.client.force_login(self.previous_user)
        self.set_session(**{self.latest_key: self.linked.pk})
        page = self.client.get(self.url)
        self.assertEqual(page.context['response'].pk, self.linked.pk)
        self.assertNotEqual(page.context['response'].pk, newer.pk)

    def test_logged_in_browser_can_complete_its_anonymous_response_with_receipt(self):
        Response.objects.create(survey=self.survey, respondent=self.respondent)
        self.grant_anonymous()
        self.client.force_login(self.respondent)
        page = self.client.get(self.url)
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context['response'].pk, self.anonymous.pk)

    def test_confirmation_metadata_requires_exact_response_id_and_valid_status(self):
        self.client.force_login(self.previous_user)
        valid = self.confirmation(self.linked, 'sent', 'captured@example.com')
        malformed = [None, [], 'sent', 1, {},
                     {**valid, 'response_id': self.anonymous.pk},
                     {**valid, 'response_id': True}, {**valid, 'response_id': str(self.linked.pk)},
                     {**valid, 'response_id': 0}, {**valid, 'response_id': 2 ** 100}]
        malformed.extend({**valid, 'status': status} for status in (None, '', 'unknown', 'SENT', [], {}, True))
        malformed.extend({**valid, 'recipient': recipient} for recipient in (None, '', '  ', [], {}, 12, True))
        for metadata in malformed:
            with self.subTest(metadata=metadata):
                self.set_session(**{self.confirmation_key: metadata})
                page = self.client.get(self.url)
                self.assertEqual(page.status_code, 200)
                self.assertEqual(page.context['confirmation_email_status'], 'unknown')
                self.assertEqual(page.context['confirmation_email_recipient'], '')
                self.assertNotContains(page, 'captured@example.com')
        self.email.assert_not_called()

    def test_valid_saved_statuses_render_without_exposing_unrelated_recipient(self):
        self.client.force_login(self.previous_user)
        for status in ('sent', 'failed', 'no_email', 'not_requested'):
            with self.subTest(status=status):
                self.set_session(**{self.confirmation_key: self.confirmation(self.linked, status, 'captured@example.com')})
                page = self.client.get(self.url)
                self.assertEqual(page.context['confirmation_email_status'], status)
                self.assertEqual(page.context['confirmation_email_recipient'], 'captured@example.com' if status == 'sent' else '')
                if status == 'sent':
                    self.assertContains(page, 'captured@example.com')
                else:
                    self.assertNotContains(page, 'captured@example.com')
                self.assert_no_answers(page)

    def test_new_device_uses_unknown_status_regardless_current_settings_or_email(self):
        self.client.force_login(self.previous_user)
        for review, requested, email in ((True, True, 'new@example.com'), (False, False, ''), (False, True, 'old@example.com')):
            with self.subTest(review=review, requested=requested, email=email):
                Survey.objects.filter(pk=self.survey.pk).update(allow_review_response=review, send_confirmation_email=requested)
                get_user_model().objects.filter(pk=self.previous_user.pk).update(email=email)
                page = self.client.get(self.url)
                self.assertEqual(page.status_code, 200)
                self.assertEqual(page.context['response'].pk, self.linked.pk)
                self.assertEqual(page.context['confirmation_email_status'], 'unknown')
                self.assertEqual(page.context['confirmation_email_recipient'], '')
                self.assertNotIn(self.confirmation_key, self.client.session)
        self.email.assert_not_called()

    def test_saved_delivery_status_recipient_and_completion_time_stay_stable(self):
        Survey.objects.filter(pk=self.survey.pk).update(send_confirmation_email=True)
        self.client.force_login(self.respondent)
        _, saved = self.submit()
        recorded = self.client.session[self.confirmation_key]
        Survey.objects.filter(pk=self.survey.pk).update(allow_review_response=True, send_confirmation_email=False)
        get_user_model().objects.filter(pk=self.respondent.pk).update(email='after@example.com')
        for _ in range(2):
            with patch('surveys.views.take.timezone.now', return_value=saved.submitted_at + timedelta(hours=2)):
                page = self.client.get(self.url)
            self.assertEqual(page.status_code, 200)
            self.assertEqual(page.context['completion_time'], saved.submitted_at)
            self.assertEqual(page.context['confirmation_email_status'], 'sent')
            self.assertEqual(page.context['confirmation_email_recipient'], 'before@example.com')
            self.assertContains(page, 'before@example.com')
            self.assertNotContains(page, 'after@example.com')
            self.assertEqual(self.client.session[self.confirmation_key], recorded)
        self.email.assert_called_once()

    def test_current_participation_gates_do_not_block_owned_completion(self):
        now = timezone.now()
        Survey.objects.filter(pk=self.survey.pk).update(
            is_active=False, starts_at=now + timedelta(days=1), expires_at=now - timedelta(days=1),
            max_responses=1, password=make_password('locked'), whitelist_emails='nobody@example.com',
        )
        self.grant_anonymous()
        self.assertEqual(self.client.get(self.url).status_code, 200)
        browser = Client()
        browser.force_login(self.previous_user)
        self.assertEqual(browser.get(self.url).status_code, 200)

    def test_success_missing_deleted_denied_and_invalid_ids_are_not_cached(self):
        cases = [('denied', self.client.get(self.url), 404)]
        for survey_id in (0, 999999, 2 ** 63, 2 ** 100):
            cases.append((f'invalid-{survey_id}', self.client.get(reverse('surveys:survey_thankyou', args=[survey_id])), 404))
        self.grant_anonymous()
        cases.append(('allowed', self.client.get(self.url), 200))
        Survey.objects.filter(pk=self.survey.pk).update(is_deleted=True)
        cases.append(('deleted', self.client.get(self.url), 404))
        for label, page, expected in cases:
            with self.subTest(label=label):
                self.assertEqual(page.status_code, expected)
                self.assertIn('no-store', page.headers['Cache-Control'])
                self.assertIn('no-cache', page.headers['Cache-Control'])
                if expected == 404:
                    self.assert_denied(page)

    def test_non_get_completion_methods_are_405_without_writes_or_sends(self):
        self.grant_anonymous()
        before = dict(self.client.session)
        counts = (Response.objects.count(), ResponseAttachment.objects.count())
        for method in ('post', 'put', 'patch', 'delete', 'head', 'options'):
            with self.subTest(method=method):
                page = getattr(self.client, method)(self.url)
                self.assertEqual(page.status_code, 405)
                self.assertIn('GET', page.headers['Allow'])
                self.assertIn('no-store', page.headers['Cache-Control'])
                self.assertIn('no-cache', page.headers['Cache-Control'])
        self.assertEqual(dict(self.client.session), before)
        self.assertEqual((Response.objects.count(), ResponseAttachment.objects.count()), counts)
        self.email.assert_not_called()
        self.captcha.assert_not_called()

    def test_completion_get_is_read_only_with_no_email_captcha_or_session_grants(self):
        self.grant_anonymous()
        before = dict(self.client.session)
        with CaptureQueriesContext(connection) as queries, patch(
            'surveys.views.take._record_response_confirmation',
        ) as record, patch('surveys.views.take.remember_anonymous_response') as remember:
            page = self.client.get(self.url)
        self.assertEqual(page.status_code, 200)
        mutations = [query['sql'] for query in queries if query['sql'].lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE'))]
        self.assertEqual(mutations, [])
        self.assertEqual(dict(self.client.session), before)
        record.assert_not_called()
        remember.assert_not_called()
        self.email.assert_not_called()
        self.captcha.assert_not_called()

    def test_completion_escapes_metadata_and_never_renders_stored_answers(self):
        title = '<script>completionTitle()</script>'
        recipient = '<img src=x onerror=completionRecipient()>'
        Survey.objects.filter(pk=self.survey.pk).update(title=title)
        self.client.force_login(self.previous_user)
        self.set_session(**{self.confirmation_key: self.confirmation(self.linked, 'sent', recipient)})
        page = self.client.get(self.url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, escape(title))
        self.assertContains(page, escape(recipient))
        self.assertNotContains(page, title)
        self.assertNotContains(page, recipient)
        self.assert_no_answers(page)
