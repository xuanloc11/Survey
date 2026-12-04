import json
import tempfile
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import check_password, make_password
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import resolve, reverse
from django.utils import timezone

from .forms import SurveyForm
from .models import Question, Response, ResponseAttachment, Survey, SurveyCollaborator
from .response_access import ANONYMOUS_RECEIPTS_KEY
from .tokens import make_survey_token, parse_survey_token


class _PasswordInputs(HTMLParser):
    def __init__(self):
        super().__init__()
        self.inputs = {}

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == 'input' and attributes.get('name') in ('password', 'remove_password'):
            self.inputs[attributes['name']] = attributes


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class SurveyPasswordTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.owner = users.create_user('password-owner', email='owner@example.com')
        cls.respondent = users.create_user('password-respondent', email='respondent@example.com')
        cls.editor = users.create_user('password-editor')
        cls.viewer = users.create_user('password-viewer')
        cls.outsider = users.create_user('password-outsider')
        cls.old_password = 'original-survey-password'
        cls.old_hash = make_password(cls.old_password)
        cls.survey = Survey.objects.create(
            creator=cls.owner, title='Protected survey', password=cls.old_hash,
            is_active=True, one_response_only=False, allow_review_response=False,
            send_confirmation_email=True,
        )
        SurveyCollaborator.objects.create(survey=cls.survey, user=cls.editor, role='editor')
        SurveyCollaborator.objects.create(survey=cls.survey, user=cls.viewer, role='viewer')
        cls.question = Question.objects.create(
            survey=cls.survey, text='PRIVATE_PASSWORD_QUESTION', question_type='text', order=1,
        )
        cls.upload = Question.objects.create(
            survey=cls.survey, text='Optional image', question_type='upload', order=2, is_required=False,
        )

    def setUp(self):
        self.take_url = reverse('surveys:survey_take', args=[self.survey.pk])
        self.edit_url = reverse('surveys:survey_edit', args=[self.survey.pk])
        self.builder_url = reverse('surveys:survey_detail_token', args=[make_survey_token(self.survey.pk)])
        self.session_key = f'survey_access_{self.survey.pk}'
        self.media_root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=self.media_root))
        self.storage_save = self.enterContext(patch(
            'django.core.files.storage.FileSystemStorage.save',
            side_effect=AssertionError('Password checks must not write uploaded files'),
        ))
        self.captcha = self.enterContext(patch('surveys.views.take.requests.post'))
        self.captcha.return_value.json.return_value = {'success': True}
        self.mail = self.enterContext(patch('surveys.views.take.send_mail', return_value=1))

    def settings_payload(self, **changes):
        survey = Survey.objects.get(pk=self.survey.pk)
        payload = {
            'title': survey.title, 'description': survey.description, 'password': '',
            'starts_at': timezone.localtime(survey.starts_at).strftime('%Y-%m-%dT%H:%M') if survey.starts_at else '',
            'expires_at': timezone.localtime(survey.expires_at).strftime('%Y-%m-%dT%H:%M') if survey.expires_at else '',
            'max_responses': survey.max_responses or '', 'whitelist_emails': survey.whitelist_emails,
        }
        for name in ('is_active', 'allow_review_response', 'send_confirmation_email', 'one_response_only'):
            if getattr(survey, name):
                payload[name] = 'on'
        payload.update(changes)
        return payload

    def assert_builder_redirect(self, response, survey_pk=None):
        self.assertEqual(response.status_code, 302)
        destination = resolve(response.url)
        self.assertEqual(destination.view_name, 'surveys:survey_detail_token')
        self.assertEqual(parse_survey_token(destination.kwargs['token']), survey_pk or self.survey.pk)

    def edit_settings(self, actor=None, **changes):
        manager = Client()
        manager.force_login(actor or self.owner)
        response = manager.post(self.edit_url, self.settings_payload(**changes))
        self.assert_builder_redirect(response)
        self.survey.refresh_from_db()
        return response

    def unlock(self, client=None, password=None, survey=None):
        client = client or self.client
        survey = survey or self.survey
        url = reverse('surveys:survey_take', args=[survey.pk])
        response = client.post(url, {'survey_password': password or self.old_password})
        self.assertRedirects(response, url, fetch_redirect_response=False)
        return client.session.get(f'survey_access_{survey.pk}')

    def answer_payload(self, *, with_upload=False):
        payload = {
            f'question_{self.question.pk}': 'A valid private answer',
            'cf-turnstile-response': 'test-captcha-token',
        }
        if with_upload:
            payload[f'question_{self.upload.pk}'] = SimpleUploadedFile(
                'test-image.png', b'nonempty-upload-bytes', content_type='image/png',
            )
        return payload

    def participation_markers(self, client=None):
        client = client or self.client
        return {
            key: value for key, value in client.session.items()
            if key == ANONYMOUS_RECEIPTS_KEY
            or key.startswith(('survey_done_', 'survey_response_', 'survey_confirmation_email_'))
        }

    def assert_password_prompt(self, response, question=None):
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['need_password'])
        self.assertNotContains(response, (question or self.question).text)

    def assert_no_submission_effects(self, expected_responses=0):
        self.assertEqual(Response.objects.count(), expected_responses)
        self.assertEqual(ResponseAttachment.objects.count(), 0)
        self.storage_save.assert_not_called()
        self.captcha.assert_not_called()
        self.mail.assert_not_called()
        self.assertEqual(list(Path(self.media_root).rglob('*')), [])

    def test_legacy_boolean_access_does_not_unlock_a_protected_survey(self):
        session = self.client.session
        session[f'survey_access_{self.survey.pk}'] = True
        session.save()
        response = self.client.get(self.take_url)
        self.assert_password_prompt(response)

    def test_remove_control_exists_only_for_a_persisted_protected_survey(self):
        protected = SurveyForm(instance=Survey.objects.get(pk=self.survey.pk))
        self.assertIn('remove_password', protected.fields)
        self.assertFalse(protected.fields['remove_password'].required)
        self.assertFalse(protected['remove_password'].value())
        self.assertNotIn('remove_password', SurveyForm().fields)
        unsaved = Survey(creator=self.owner, title='Unsaved', password=self.old_hash)
        self.assertNotIn('remove_password', SurveyForm(instance=unsaved).fields)
        Survey.objects.filter(pk=self.survey.pk).update(password='')
        self.assertNotIn('remove_password', SurveyForm(instance=Survey.objects.get(pk=self.survey.pk)).fields)

    def test_protected_edit_and_builder_show_an_unchecked_native_remove_control(self):
        self.client.force_login(self.owner)
        for url in (self.edit_url, self.builder_url):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                parser = _PasswordInputs()
                parser.feed(response.content.decode())
                self.assertIn('remove_password', parser.inputs)
                self.assertEqual(parser.inputs['remove_password']['type'], 'checkbox')
                self.assertNotIn('checked', parser.inputs['remove_password'])
                self.assertIn('password', parser.inputs)
                self.assertFalse(parser.inputs['password'].get('value'))
                self.assertNotContains(response, self.old_hash)
                self.assertNotContains(response, self.old_password)

    def test_create_and_unprotected_edit_pages_hide_the_remove_control(self):
        self.client.force_login(self.owner)
        Survey.objects.filter(pk=self.survey.pk).update(password='')
        for url in (reverse('surveys:survey_create'), self.edit_url, self.builder_url):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                parser = _PasswordInputs()
                parser.feed(response.content.decode())
                self.assertNotIn('remove_password', parser.inputs)

    def test_owner_and_editor_keep_exact_old_hash_when_remove_is_unchecked(self):
        for actor in (self.owner, self.editor):
            for remove_value in (None, ''):
                with self.subTest(actor=actor.username, remove_value=remove_value):
                    changes = {'title': f'Edited by {actor.username}'}
                    if remove_value is not None:
                        changes['remove_password'] = remove_value
                    with patch('surveys.views.survey.make_password', wraps=make_password) as hash_password:
                        self.edit_settings(actor, **changes)
                    hash_password.assert_not_called()
                    self.assertEqual(self.survey.password, self.old_hash)
                    self.assertEqual(self.survey.title, changes['title'])

    def test_owner_and_editor_can_explicitly_remove_a_password(self):
        for actor in (self.owner, self.editor):
            with self.subTest(actor=actor.username):
                Survey.objects.filter(pk=self.survey.pk).update(password=self.old_hash)
                with patch('surveys.views.survey.make_password', wraps=make_password) as hash_password:
                    self.edit_settings(actor, remove_password='on', title='Password removed')
                hash_password.assert_not_called()
                self.assertEqual(self.survey.password, '')
                self.assertEqual(self.survey.title, 'Password removed')

    def test_removal_and_new_password_conflict_is_bound_and_saves_nothing(self):
        self.client.force_login(self.owner)
        before = Survey.objects.values().get(pk=self.survey.pk)
        response = self.client.post(self.edit_url, self.settings_payload(
            title='Must not be saved', description='Must also not be saved',
            password='new-password', remove_password='on', is_active='',
        ))
        self.assertEqual(response.status_code, 200)
        form = response.context['form']
        self.assertTrue(form.is_bound)
        self.assertIn('remove_password', form.errors)
        self.assertEqual(form['title'].value(), 'Must not be saved')
        self.assertTrue(form['remove_password'].value())
        self.assertEqual(Survey.objects.values().get(pk=self.survey.pk), before)
        self.assert_no_submission_effects()

    def test_replacement_password_is_hashed_once_when_removal_is_unchecked(self):
        with patch('surveys.views.survey.make_password', wraps=make_password) as hash_password:
            self.edit_settings(password='replacement-password')
        hash_password.assert_called_once_with('replacement-password')
        self.assertTrue(check_password('replacement-password', self.survey.password))
        self.assertFalse(check_password(self.old_password, self.survey.password))

    def test_extra_remove_flag_on_create_is_ignored_and_new_password_is_hashed_once(self):
        self.client.force_login(self.owner)
        with patch('surveys.views.survey.make_password', wraps=make_password) as hash_password:
            response = self.client.post(reverse('surveys:survey_create'), self.settings_payload(
                title='New protected survey', password='new-create-password', remove_password='on',
            ))
        created = Survey.objects.get(title='New protected survey')
        self.assert_builder_redirect(response, created.pk)
        hash_password.assert_called_once_with('new-create-password')
        self.assertTrue(check_password('new-create-password', created.password))
        self.assertFalse(created.is_active)

    def test_extra_remove_flag_on_unprotected_edit_does_not_prevent_setting_password(self):
        Survey.objects.filter(pk=self.survey.pk).update(password='')
        self.edit_settings(password='newly-protected-password', remove_password='on')
        self.assertTrue(check_password('newly-protected-password', self.survey.password))

    def test_extra_remove_flag_on_blank_create_and_unprotected_edit_stays_blank(self):
        Survey.objects.filter(pk=self.survey.pk).update(password='')
        self.edit_settings(remove_password='on')
        self.assertEqual(self.survey.password, '')
        self.client.force_login(self.owner)
        response = self.client.post(reverse('surveys:survey_create'), self.settings_payload(
            title='New unprotected survey', remove_password='on',
        ))
        created = Survey.objects.get(title='New unprotected survey')
        self.assert_builder_redirect(response, created.pk)
        self.assertEqual(created.password, '')

    def test_viewer_and_outsider_cannot_remove_or_rotate_passwords(self):
        before = Survey.objects.values().get(pk=self.survey.pk)
        for actor in (self.viewer, self.outsider):
            self.client.force_login(actor)
            for changes in ({'remove_password': 'on'}, {'password': 'unauthorized-password'}):
                with self.subTest(actor=actor.username, changes=changes):
                    response = self.client.post(self.edit_url, self.settings_payload(**changes))
                    self.assertRedirects(
                        response, reverse('surveys:survey_detail', args=[self.survey.pk]),
                        fetch_redirect_response=False,
                    )
                    self.assertEqual(Survey.objects.values().get(pk=self.survey.pk), before)

    def test_anonymous_password_settings_edit_redirects_to_login(self):
        response = self.client.post(self.edit_url, self.settings_payload(remove_password='on'))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.startswith(reverse('surveys:login') + '?next='))
        self.assertEqual(Survey.objects.get(pk=self.survey.pk).password, self.old_hash)

    def test_real_password_unlock_stores_a_proof_without_plaintext_or_raw_hash(self):
        proof = self.unlock()
        self.assertTrue(proof)
        self.assertIsNot(proof, True)
        serialized = json.dumps(proof)
        self.assertNotIn(self.old_password, serialized)
        self.assertNotIn(self.old_hash, serialized)
        response = self.client.get(self.take_url)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context['need_password'])
        self.assertContains(response, self.question.text)
        self.assert_no_submission_effects()

    def test_wrong_password_does_not_create_an_access_grant(self):
        response = self.client.post(self.take_url, {'survey_password': 'incorrect-password'})
        self.assert_password_prompt(response)
        self.assertFalse(self.client.session.get(self.session_key))
        self.assert_no_submission_effects()

    def test_malformed_and_wrong_grants_block_get_and_post_without_submission_effects(self):
        invalid_grants = (
            True, 1, False, None, '', 'not-a-valid-proof', self.old_password, self.old_hash,
            [], ['not-a-proof'], {}, {'survey_id': self.survey.pk, 'proof': 'invalid'},
        )
        for grant in invalid_grants:
            for method in ('get', 'post'):
                with self.subTest(grant=grant, method=method):
                    client = Client()
                    session = client.session
                    session[self.session_key] = grant
                    session.save()
                    before = self.participation_markers(client)
                    response = (
                        client.get(self.take_url) if method == 'get'
                        else client.post(self.take_url, self.answer_payload(with_upload=True))
                    )
                    self.assert_password_prompt(response)
                    self.assertEqual(self.participation_markers(client), before)
                    self.assert_no_submission_effects()

    def test_actual_proof_cannot_be_copied_to_another_survey_even_with_the_same_hash(self):
        proof = self.unlock()
        other = Survey.objects.create(
            creator=self.owner, title='Other protected survey', password=self.old_hash, is_active=True,
        )
        other_question = Question.objects.create(
            survey=other, text='OTHER_PRIVATE_QUESTION', question_type='text', order=1,
        )
        other_url = reverse('surveys:survey_take', args=[other.pk])
        for method in ('get', 'post'):
            with self.subTest(method=method):
                session = self.client.session
                session[f'survey_access_{other.pk}'] = proof
                session.save()
                response = (
                    self.client.get(other_url) if method == 'get'
                    else self.client.post(other_url, {
                        f'question_{other_question.pk}': 'Must not save', 'cf-turnstile-response': 'token',
                    })
                )
                self.assert_password_prompt(response, other_question)
                self.assert_no_submission_effects()

    def test_rotated_password_invalidates_real_old_grants_for_anonymous_and_authenticated_requests(self):
        for actor in (None, self.respondent):
            with self.subTest(actor=actor.username if actor else 'anonymous'):
                Survey.objects.filter(pk=self.survey.pk).update(password=self.old_hash)
                client = Client()
                if actor:
                    client.force_login(actor)
                old_proof = self.unlock(client)
                before = self.participation_markers(client)
                self.edit_settings(password='rotated-password')
                self.assert_password_prompt(client.get(self.take_url))
                session = client.session
                session[self.session_key] = old_proof
                session.save()
                response = client.post(self.take_url, self.answer_payload(with_upload=True))
                self.assert_password_prompt(response)
                self.assertEqual(self.participation_markers(client), before)
                self.assert_no_submission_effects()

    def test_correct_new_password_reunlocks_and_allows_a_real_submission(self):
        self.client.force_login(self.respondent)
        old_proof = self.unlock()
        self.edit_settings(password='rotated-password')
        self.assert_password_prompt(self.client.post(self.take_url, {'survey_password': self.old_password}))
        new_proof = self.unlock(password='rotated-password')
        self.assertNotEqual(new_proof, old_proof)
        response = self.client.post(self.take_url, self.answer_payload())
        self.assertRedirects(
            response, reverse('surveys:survey_thankyou', args=[self.survey.pk]), fetch_redirect_response=False,
        )
        saved = Response.objects.get(survey=self.survey)
        self.assertEqual(saved.respondent, self.respondent)
        self.assertEqual(saved.response_data[str(self.question.pk)], 'A valid private answer')
        self.mail.assert_called_once()
        self.captcha.assert_not_called()
        self.storage_save.assert_not_called()

    def test_unchanged_password_settings_edit_retains_the_existing_grant(self):
        proof = self.unlock()
        self.edit_settings(title='A new title', description='Only settings changed')
        self.assertEqual(self.survey.password, self.old_hash)
        self.assertEqual(self.client.session[self.session_key], proof)
        response = self.client.get(self.take_url)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context['need_password'])
        self.assertContains(response, self.question.text)
        self.assert_no_submission_effects()

    def test_explicit_removal_opens_entry_and_readding_password_rejects_the_old_proof(self):
        proof = self.unlock()
        self.edit_settings(remove_password='on')
        response = self.client.get(self.take_url)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context['need_password'])
        self.assertContains(response, self.question.text)
        self.edit_settings(password=self.old_password)
        session = self.client.session
        session[self.session_key] = proof
        session.save()
        self.assert_password_prompt(self.client.get(self.take_url))
        self.assert_no_submission_effects()

    def test_removing_password_does_not_bypass_whitelist_or_draft_restrictions(self):
        self.edit_settings(remove_password='on', whitelist_emails='allowed@example.com')
        anonymous = self.client.get(self.take_url)
        self.assertEqual(anonymous.status_code, 302)
        self.assertTrue(anonymous.url.startswith(reverse('surveys:login') + '?next='))
        self.client.force_login(self.respondent)
        denied = self.client.get(self.take_url)
        self.assertRedirects(
            denied, reverse('surveys:survey_detail', args=[self.survey.pk]), fetch_redirect_response=False,
        )
        self.edit_settings(is_active='', whitelist_emails='')
        closed = self.client.get(self.take_url)
        self.assertEqual(closed.status_code, 200)
        self.assertTrue(closed.context['survey_closed'])
        self.assertNotContains(closed, self.question.text)
        self.assert_no_submission_effects()

    def test_password_checks_still_apply_before_preview_query_string_on_real_take(self):
        response = self.client.get(self.take_url + '?preview=1')
        self.assert_password_prompt(response)
        self.assert_no_submission_effects()

    def test_authorized_preview_still_bypasses_password_without_creating_a_grant(self):
        self.client.force_login(self.owner)
        before = dict(self.client.session)
        response = self.client.post(
            reverse('surveys:survey_preview', args=[self.survey.pk]), self.answer_payload(),
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['preview_mode'])
        self.assertTrue(response.context['preview_success'])
        self.assertEqual(dict(self.client.session), before)
        self.assert_no_submission_effects()

    def test_anonymous_review_receipt_remains_valid_after_password_rotation(self):
        Survey.objects.filter(pk=self.survey.pk).update(allow_review_response=True)
        saved = Response.objects.create(
            survey=self.survey, response_data={str(self.question.pk): 'Previously saved answer'},
        )
        session = self.client.session
        session[ANONYMOUS_RECEIPTS_KEY] = [saved.pk]
        session.save()
        markers = self.participation_markers()
        self.edit_settings(password='rotated-password')
        response = self.client.get(reverse('surveys:survey_review_response', args=[saved.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Previously saved answer')
        self.assertEqual(self.participation_markers(), markers)
        self.assertNotIn(self.session_key, self.client.session)
        self.assert_no_submission_effects(expected_responses=1)

    def test_password_rotation_does_not_reset_anonymous_receipts_or_one_response_limit(self):
        Survey.objects.filter(pk=self.survey.pk).update(one_response_only=True)
        self.unlock()
        first = self.client.post(self.take_url, self.answer_payload())
        self.assertEqual(first.status_code, 302)
        saved = Response.objects.get(survey=self.survey)
        markers = self.participation_markers()
        self.assertEqual(markers[ANONYMOUS_RECEIPTS_KEY], [saved.pk])
        self.assertTrue(markers[f'survey_done_{self.survey.pk}'])
        self.assertEqual(markers[f'survey_response_{self.survey.pk}'], saved.pk)
        self.captcha.reset_mock()
        self.mail.reset_mock()
        self.edit_settings(password='rotated-password')
        self.assert_password_prompt(self.client.post(self.take_url, self.answer_payload(with_upload=True)))
        self.unlock(password='rotated-password')
        duplicate = self.client.post(self.take_url, self.answer_payload(with_upload=True))
        self.assertRedirects(
            duplicate, reverse('surveys:survey_thankyou', args=[self.survey.pk]), fetch_redirect_response=False,
        )
        self.assertEqual(self.participation_markers(), markers)
        self.assert_no_submission_effects(expected_responses=1)
