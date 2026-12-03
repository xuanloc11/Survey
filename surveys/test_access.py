from datetime import timedelta
from html.parser import HTMLParser
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.core import signing
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import Question, Response, ResponseAttachment, Survey, SurveyCollaborator
from .tokens import SURVEY_TOKEN_SALT, make_survey_token


class _DetailLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hrefs = []

    def handle_starttag(self, tag, attrs):
        if tag == 'a':
            self.hrefs.extend(value for key, value in attrs if key == 'href')


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class SurveyAccessTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.owner = users.create_user('access-owner', email='owner@example.com')
        cls.coowner = users.create_user('access-coowner', email='coowner@example.com')
        cls.editor = users.create_user('access-editor', email='editor@example.com')
        cls.viewer = users.create_user('access-viewer', email='viewer@example.com')
        cls.outsider = users.create_user('access-outsider', email='outsider@example.com')
        cls.staff = users.create_user('access-staff', email='staff@example.com', is_staff=True)
        cls.survey = Survey.objects.create(
            title='Public survey metadata', description='Public summary of the survey',
            creator=cls.owner, is_active=True, one_response_only=False,
        )
        for user, role in ((cls.coowner, 'owner'), (cls.editor, 'editor'), (cls.viewer, 'viewer')):
            SurveyCollaborator.objects.create(survey=cls.survey, user=user, role=role)
        cls.text = Question.objects.create(
            survey=cls.survey, text='PRIVATE_TEXT_QUESTION', question_type='text', order=1,
            subtitle='PRIVATE_TEXT_SUBTITLE',
        )
        cls.single = Question.objects.create(
            survey=cls.survey, text='PRIVATE_SINGLE_QUESTION', question_type='single', order=2,
            options=['PRIVATE_SINGLE_BLUE', 'PRIVATE_SINGLE_GREEN'], subtitle='PRIVATE_SINGLE_SUBTITLE',
        )
        cls.multiple = Question.objects.create(
            survey=cls.survey, text='PRIVATE_MULTIPLE_QUESTION', question_type='multiple', order=3,
            options=['PRIVATE_MULTIPLE_WEB', 'PRIVATE_MULTIPLE_MOBILE'],
            subtitle='PRIVATE_MULTIPLE_SUBTITLE',
        )
        cls.upload = Question.objects.create(
            survey=cls.survey, text='PRIVATE_UPLOAD_QUESTION', question_type='upload', order=4,
            subtitle='PRIVATE_UPLOAD_SUBTITLE', is_required=False,
        )
        cls.structural_questions = []
        for order, kind in enumerate(('section', 'description', 'image', 'video'), 5):
            cls.structural_questions.append(Question.objects.create(
                survey=cls.survey, text=f'PRIVATE_{kind.upper()}_QUESTION', question_type=kind,
                order=order, subtitle=f'PRIVATE_{kind.upper()}_SUBTITLE',
                media_url=f'/media/PRIVATE_{kind.upper()}_MEDIA',
            ))

    def setUp(self):
        self.token = make_survey_token(self.survey.pk)
        self.detail_url = reverse('surveys:survey_detail_token', args=[self.token])
        self.numeric_url = reverse('surveys:survey_detail', args=[self.survey.pk])
        self.edit_url = reverse('surveys:survey_edit_token', args=[self.token])
        self.take_url = reverse('surveys:survey_take', args=[self.survey.pk])
        self.captcha = self.enterContext(patch(
            'requests.post', side_effect=AssertionError('Access checks must not call captcha HTTP'),
        ))
        self.mail = self.enterContext(patch(
            'surveys.views.take.send_mail', side_effect=AssertionError('Access checks must not send email'),
        ))

    def login_as(self, user):
        if user is None:
            self.client.logout()
        else:
            self.client.force_login(user)

    def collaborators(self):
        return list(SurveyCollaborator.objects.order_by('pk').values())

    def participation_markers(self):
        return {
            key: value for key, value in self.client.session.items()
            if key == 'anon_session_id' or key.startswith(('survey_access_', 'survey_done_', 'survey_response_'))
        }

    def links(self, response):
        parsed = _DetailLinks()
        parsed.feed(response.content.decode())
        return parsed.hrefs

    def assert_no_side_effects(self, before, markers=None):
        self.assertEqual(self.collaborators(), before)
        self.assertEqual(self.participation_markers(), {} if markers is None else markers)
        self.assertFalse(Response.objects.exists())
        self.assertFalse(ResponseAttachment.objects.exists())
        self.captcha.assert_not_called()
        self.mail.assert_not_called()

    def assert_private_question_body_hidden(self, response):
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.survey.title)
        self.assertContains(response, self.survey.description)
        self.assertNotContains(response, 'PRIVATE_')
        self.assertFalse(response.context['can_view_results'])
        self.assertFalse(response.context['can_edit'])
        self.assertFalse(list(response.context['questions']))
        for route in ('survey_results', 'survey_preview', 'survey_collaborators', 'survey_edit'):
            self.assertNotIn(reverse(f'surveys:{route}', args=[self.survey.pk]), self.links(response))
        self.assertNotIn(self.edit_url, self.links(response))
        self.assertFalse(response.context.get('share_link_edit'))

    def test_edit_token_creator_coowner_and_editor_enter_existing_builder_without_role_changes(self):
        before = self.collaborators()
        for user in (self.owner, self.coowner, self.editor):
            self.login_as(user)
            with self.subTest(user=user.username):
                response = self.client.get(self.edit_url)
                self.assertEqual(response.status_code, 302)
                builder = self.client.get(response['Location'], follow=True)
                self.assertEqual(builder.status_code, 200)
                self.assertTemplateUsed(builder, 'surveys/survey_management/survey_builder.html')
                self.assertTrue(builder.context['can_edit'])
                self.assert_no_side_effects(before)

    def test_public_take_token_cannot_grant_viewer_outsider_or_staff_edit_access(self):
        before = self.collaborators()
        for user in (self.viewer, self.outsider, self.staff):
            self.login_as(user)
            with self.subTest(user=user.username):
                response = self.client.get(self.edit_url)
                self.assertEqual(response.status_code, 403)
                self.assertNotContains(response, 'PRIVATE_', status_code=403)
                self.assertEqual(self.collaborators(), before)
                # Having followed the edit URL must not unlock preview or JSON
                # mutations, even for an authenticated staff account.
                self.assertEqual(self.client.get(reverse(
                    'surveys:survey_preview', args=[self.survey.pk],
                )).status_code, 403)
                mutation = self.client.post(reverse('surveys:question_update_ajax', args=[self.text.pk]),
                                            '{"text":"Unauthorized edit"}', content_type='application/json')
                self.assertEqual(mutation.status_code, 403)
                self.text.refresh_from_db()
                self.assertEqual(self.text.text, 'PRIVATE_TEXT_QUESTION')
                self.assert_no_side_effects(before)

    def test_edit_token_only_accepts_get_and_non_get_never_changes_collaborators(self):
        before = self.collaborators()
        for user in (None, self.owner, self.coowner, self.editor, self.viewer, self.outsider, self.staff):
            self.login_as(user)
            for method in ('POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS'):
                with self.subTest(user=getattr(user, 'username', 'anonymous'), method=method):
                    response = self.client.generic(method, self.edit_url)
                    self.assertEqual(response.status_code, 405)
                    self.assertEqual(response['Allow'], 'GET')
                    self.assert_no_side_effects(before)

    def test_anonymous_edit_entrypoint_is_login_shortcut_then_checks_actual_role(self):
        before = self.collaborators()
        self.login_as(None)
        response = self.client.get(self.edit_url)
        self.assertEqual(response.status_code, 302)
        redirect = urlsplit(response['Location'])
        self.assertEqual(redirect.path, reverse('surveys:login'))
        self.assertEqual(parse_qs(redirect.query).get('next'), [self.edit_url])
        self.assert_no_side_effects(before)
        self.login_as(self.outsider)
        self.assertEqual(self.client.get(self.edit_url).status_code, 403)
        self.assert_no_side_effects(before)
        self.login_as(self.editor)
        self.assertEqual(self.client.get(self.edit_url).status_code, 302)
        self.assert_no_side_effects(before)

    def test_edit_entrypoint_preserves_existing_participation_session_state(self):
        self.login_as(self.editor)
        before = self.collaborators()
        markers = {
            f'survey_access_{self.survey.pk}': True,
            f'survey_done_{self.survey.pk}': True,
            f'survey_response_{self.survey.pk}': 987654,
            'anon_session_id': 'existing-session-marker',
        }
        session = self.client.session
        session.update(markers)
        session.save()
        response = self.client.get(self.edit_url, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['can_edit'])
        self.assert_no_side_effects(before, markers)

    def test_old_edit_link_respects_editor_downgrade_then_revocation_in_same_session(self):
        manager = Client()
        manager.force_login(self.owner)
        management_url = reverse('surveys:survey_collaborators', args=[self.survey.pk])
        collaborator = SurveyCollaborator.objects.get(survey=self.survey, user=self.editor)
        self.login_as(self.editor)
        self.assertEqual(self.client.get(self.edit_url).status_code, 302)

        for action, can_view_results in (('update', True), ('remove', False)):
            with self.subTest(action=action):
                change = manager.post(management_url, {
                    'action': action, 'collab_id': collaborator.pk,
                    'role': SurveyCollaborator.ROLE_VIEWER,
                })
                self.assertRedirects(change, management_url, fetch_redirect_response=False)
                before = self.collaborators()
                if action == 'update':
                    collaborator.refresh_from_db()
                    self.assertEqual(collaborator.role, SurveyCollaborator.ROLE_VIEWER)
                else:
                    self.assertFalse(SurveyCollaborator.objects.filter(pk=collaborator.pk).exists())

                self.assertEqual(self.client.get(self.edit_url).status_code, 403)
                self.assertEqual(self.client.get(reverse(
                    'surveys:survey_preview', args=[self.survey.pk],
                )).status_code, 403)
                mutation = self.client.post(reverse('surveys:question_update_ajax', args=[self.text.pk]),
                                            '{"text":"Revoked edit"}', content_type='application/json')
                self.assertEqual(mutation.status_code, 403)
                self.text.refresh_from_db()
                self.assertEqual(self.text.text, 'PRIVATE_TEXT_QUESTION')
                detail = self.client.get(self.detail_url)
                self.assertEqual(detail.status_code, 200)
                self.assertFalse(detail.context['can_edit'])
                self.assertIs(detail.context['can_view_results'], can_view_results)
                self.assertFalse(detail.context.get('share_link_edit'))
                if can_view_results:
                    self.assertContains(detail, self.text.text)
                else:
                    self.assert_private_question_body_hidden(detail)
                self.assert_no_side_effects(before)

    def test_owner_and_coowner_can_explicitly_assign_editor_through_collaborators(self):
        management_url = reverse('surveys:survey_collaborators', args=[self.survey.pk])
        for manager, target in ((self.owner, self.outsider), (self.coowner, self.staff)):
            with self.subTest(manager=manager.username, target=target.username):
                self.login_as(target)
                self.assertEqual(self.client.get(self.edit_url).status_code, 403)
                self.assertFalse(SurveyCollaborator.objects.filter(
                    survey=self.survey, user=target,
                ).exists())
                previous_count = SurveyCollaborator.objects.count()

                self.login_as(manager)
                assignment = self.client.post(management_url, {
                    'action': 'add', 'user': target.username,
                    'role': SurveyCollaborator.ROLE_EDITOR,
                })
                self.assertRedirects(assignment, management_url, fetch_redirect_response=False)
                self.assertEqual(SurveyCollaborator.objects.count(), previous_count + 1)
                self.assertEqual(SurveyCollaborator.objects.get(
                    survey=self.survey, user=target,
                ).role, SurveyCollaborator.ROLE_EDITOR)

                before = self.collaborators()
                self.login_as(target)
                builder = self.client.get(self.edit_url, follow=True)
                self.assertEqual(builder.status_code, 200)
                self.assertTemplateUsed(builder, 'surveys/survey_management/survey_builder.html')
                self.assertTrue(builder.context['can_edit'])
                self.assertEqual(builder.context['user_role'], SurveyCollaborator.ROLE_EDITOR)
                self.assert_no_side_effects(before)

    def test_deleted_survey_edit_shortcut_and_numeric_or_token_detail_return_404(self):
        Survey.objects.filter(pk=self.survey.pk).update(is_deleted=True, is_active=False)
        before = self.collaborators()
        for user in (None, self.owner, self.coowner, self.editor, self.viewer, self.outsider, self.staff):
            self.login_as(user)
            for url in (self.detail_url, self.numeric_url):
                with self.subTest(user=getattr(user, 'username', 'anonymous'), url=url):
                    response = self.client.get(url, follow=True)
                    self.assertEqual(response.status_code, 404)
                    self.assertNotContains(response, 'PRIVATE_', status_code=404)
                    self.assert_no_side_effects(before)
            if user is not None:
                with self.subTest(user=user.username, url=self.edit_url):
                    self.assertEqual(self.client.get(self.edit_url).status_code, 404)
                    self.assert_no_side_effects(before)

    def test_missing_or_invalid_signed_links_do_not_grant_any_collaborator_role(self):
        self.login_as(self.outsider)
        before = self.collaborators()
        missing = reverse('surveys:survey_edit_token', args=[make_survey_token(999999)])
        self.assertEqual(self.client.get(missing).status_code, 404)
        for token in ('invalid-signature', self.token + 'tampered'):
            with self.subTest(token=token):
                response = self.client.get(reverse('surveys:survey_edit_token', args=[token]))
                self.assertRedirects(response, reverse('surveys:home'), fetch_redirect_response=False)
                self.assert_no_side_effects(before)

    def test_signed_non_id_payloads_are_rejected_without_role_or_session_changes(self):
        self.login_as(self.owner)
        before = self.collaborators()
        for payload in (None, [], {'survey': self.survey.pk}, 'not-an-id'):
            token = signing.dumps(payload, salt=SURVEY_TOKEN_SALT)
            for route in ('survey_edit_token', 'survey_detail_token'):
                with self.subTest(payload=payload, route=route):
                    response = self.client.get(reverse(f'surveys:{route}', args=[token]))
                    self.assertRedirects(response, reverse('surveys:home'), fetch_redirect_response=False)
                    self.assert_no_side_effects(before)

    def test_public_detail_only_shows_metadata_for_anonymous_outsider_and_staff(self):
        before = self.collaborators()
        for user in (None, self.outsider, self.staff):
            self.login_as(user)
            for url in (self.detail_url, self.numeric_url):
                with self.subTest(user=getattr(user, 'username', 'anonymous'), url=url):
                    response = self.client.get(url, follow=True)
                    self.assertTemplateUsed(response, 'surveys/survey_management/survey_detail.html')
                    self.assert_private_question_body_hidden(response)
                    self.assert_no_side_effects(before)

    def test_public_detail_ignores_attempts_to_enable_edit_or_preview_by_query_string(self):
        before = self.collaborators()
        for user in (None, self.outsider, self.staff):
            self.login_as(user)
            with self.subTest(user=getattr(user, 'username', 'anonymous')):
                response = self.client.get(self.detail_url, {
                    'preview': '1', 'edit': '1', 'can_edit': 'true', 'user_role': 'owner',
                })
                self.assert_private_question_body_hidden(response)
                self.assert_no_side_effects(before)

    def test_authorized_detail_exposes_question_body_only_to_owner_coowner_editor_or_viewer(self):
        before = self.collaborators()
        expected_ids = set(self.survey.questions.values_list('pk', flat=True))
        for user in (self.owner, self.coowner, self.editor, self.viewer):
            self.login_as(user)
            with self.subTest(user=user.username):
                response = self.client.get(self.detail_url)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.context['can_view_results'])
                self.assertEqual({question.pk for question in response.context['questions']}, expected_ids)
                for question in self.survey.questions.all():
                    self.assertContains(response, question.text)
                self.assert_no_side_effects(before)

    def test_viewer_detail_renders_options_subtitles_and_media_without_fake_structural_choices(self):
        self.login_as(self.viewer)
        response = self.client.get(self.detail_url)
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'surveys/survey_management/survey_detail.html')
        self.assertFalse(response.context['can_edit'])
        self.assertTrue(response.context['can_view_results'])
        for question in (self.single, self.multiple):
            for option in question.options:
                self.assertContains(response, option)
        for question in self.survey.questions.all():
            self.assertContains(response, question.subtitle)
        for question in self.structural_questions:
            if question.question_type in ('image', 'video'):
                self.assertContains(response, question.media_url)
        self.assertNotContains(response, 'Chưa có lựa chọn nào')
        hrefs = self.links(response)
        self.assertIn(reverse('surveys:survey_results', args=[self.survey.pk]), hrefs)
        for route in ('survey_edit', 'survey_preview', 'survey_collaborators', 'question_add'):
            self.assertNotIn(reverse(f'surveys:{route}', args=[self.survey.pk]), hrefs)
        self.assertNotIn(self.edit_url, hrefs)
        self.assertFalse(response.context.get('share_link_edit'))

    def test_detail_status_precedence_and_take_cta_match_actual_availability(self):
        now = timezone.now()
        Response.objects.create(survey=self.survey, respondent=self.outsider)
        defaults = {'is_active': True, 'starts_at': None, 'expires_at': None, 'max_responses': None}
        statuses = (
            ('draft', {'is_active': False, 'starts_at': now + timedelta(days=1),
                       'expires_at': now - timedelta(days=1), 'max_responses': 1}),
            ('scheduled', {'starts_at': now + timedelta(days=1),
                           'expires_at': now - timedelta(days=1), 'max_responses': 1}),
            ('expired', {'expires_at': now - timedelta(seconds=1), 'max_responses': 1}),
            ('full', {'max_responses': 1}),
            ('active', {}),
        )
        for user in (None, self.outsider, self.viewer):
            self.login_as(user)
            for status, fields in statuses:
                with self.subTest(user=getattr(user, 'username', 'anonymous'), status=status):
                    Survey.objects.filter(pk=self.survey.pk).update(**{**defaults, **fields})
                    with patch('surveys.views.survey.timezone.now', return_value=now):
                        response = self.client.get(self.detail_url)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.context['survey_status'], status)
                    self.assertIs(response.context['can_take'], status == 'active')
                    take_paths = {self.take_url, reverse('surveys:survey_take_token', args=[self.token])}
                    linked_take_paths = {urlsplit(href).path for href in self.links(response)} & take_paths
                    self.assertEqual(bool(linked_take_paths), status == 'active')
                    if user != self.viewer:
                        self.assert_private_question_body_hidden(response)

    def test_detail_status_boundaries_and_zero_response_limit_remain_active(self):
        self.login_as(self.outsider)
        now = timezone.now()
        Survey.objects.filter(pk=self.survey.pk).update(starts_at=now, expires_at=now, max_responses=0)
        with patch('surveys.views.survey.timezone.now', return_value=now):
            response = self.client.get(self.detail_url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['survey_status'], 'active')
        self.assertIs(response.context['can_take'], True)
        self.assert_private_question_body_hidden(response)

    def test_remaining_slots_clamps_zero_and_unlimited_limits_have_no_slot_count(self):
        Response.objects.bulk_create([
            Response(survey=self.survey, respondent=self.outsider) for _ in range(3)
        ])
        before = self.collaborators()
        response_ids = list(Response.objects.order_by('pk').values_list('pk', flat=True))
        for user in (None, self.viewer, self.editor):
            self.login_as(user)
            for limit, remaining, status in (
                (2, 0, 'full'), (3, 0, 'full'), (5, 2, 'active'),
                (0, None, 'active'), (None, None, 'active'),
            ):
                with self.subTest(user=getattr(user, 'username', 'anonymous'), limit=limit):
                    Survey.objects.filter(pk=self.survey.pk).update(max_responses=limit)
                    response = self.client.get(self.detail_url)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.context['responses_count'], 3)
                    self.assertEqual(response.context['remaining_slots'], remaining)
                    self.assertEqual(response.context['survey_status'], status)
                    self.assertIs(response.context['can_take'], status == 'active')
                    self.assertEqual(self.collaborators(), before)
                    self.assertEqual(list(Response.objects.order_by('pk').values_list(
                        'pk', flat=True,
                    )), response_ids)
                    self.assertFalse(ResponseAttachment.objects.exists())
                    self.assertEqual(self.participation_markers(), {})
        self.captcha.assert_not_called()
        self.mail.assert_not_called()

    def test_active_public_take_still_renders_answer_form_without_creating_edit_access(self):
        before = self.collaborators()
        self.login_as(None)
        for url in (self.take_url, reverse('surveys:survey_take_token', args=[self.token])):
            with self.subTest(url=url):
                response = self.client.get(url, follow=True)
                self.assertEqual(response.status_code, 200)
                self.assertTemplateUsed(response, 'surveys/survey_management/survey_take.html')
                self.assertFalse(response.context.get('preview_mode'))
                self.assertFalse(response.context.get('survey_closed'))
                self.assertIn(f'question_{self.text.pk}', response.context['response_form'].fields)
                self.assertContains(response, self.text.text)
                self.assertEqual(self.collaborators(), before)
                self.captcha.assert_not_called()
                self.mail.assert_not_called()
        self.login_as(self.outsider)
        self.assertEqual(self.client.get(self.edit_url).status_code, 403)
        self.assertEqual(self.collaborators(), before)

    def test_edit_link_cannot_bypass_real_take_draft_future_password_or_whitelist_gates(self):
        self.login_as(self.outsider)
        before = self.collaborators()
        self.assertEqual(self.client.get(self.edit_url).status_code, 403)
        defaults = {'is_active': True, 'starts_at': None, 'password': '', 'whitelist_emails': ''}
        for gate, fields in (
            ('draft', {'is_active': False}),
            ('scheduled', {'starts_at': timezone.now() + timedelta(days=1)}),
            ('password', {'password': make_password('private-survey')}),
            ('whitelist', {'whitelist_emails': 'allowed@example.com'}),
        ):
            with self.subTest(gate=gate):
                Survey.objects.filter(pk=self.survey.pk).update(**{**defaults, **fields})
                response = self.client.get(self.take_url + '?edit=1&preview=1')
                if gate in ('draft', 'scheduled'):
                    self.assertEqual(response.status_code, 200)
                    self.assertTrue(response.context['survey_closed'])
                elif gate == 'password':
                    self.assertEqual(response.status_code, 200)
                    self.assertTrue(response.context['need_password'])
                else:
                    self.assertEqual(response.status_code, 302)
                self.assertNotIn(b'PRIVATE_TEXT_QUESTION', response.content)
                self.assertEqual(self.collaborators(), before)
                self.assertFalse(Response.objects.exists())
                self.assertFalse(ResponseAttachment.objects.exists())
                self.captcha.assert_not_called()
                self.mail.assert_not_called()
