from html.parser import HTMLParser
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from .models import Response, ResponseAttachment, Survey, SurveyCollaborator


class _CollaboratorLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hrefs = []

    def handle_starttag(self, tag, attrs):
        if tag == 'a':
            self.hrefs.extend(value for key, value in attrs if key == 'href')


class _AddRoleSelection(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_add_role = False
        self.selected_values = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'select':
            self.in_add_role = attrs.get('id') == 'id_role'
        elif tag == 'option' and self.in_add_role and 'selected' in attrs:
            self.selected_values.append(attrs.get('value'))

    def handle_endtag(self, tag):
        if tag == 'select':
            self.in_add_role = False


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class SurveyCollaboratorTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.creator = users.create_user('collab-creator', email='creator@example.test')
        cls.coowner = users.create_user('secret-coowner', email='private-owner@example.test')
        cls.editor = users.create_user('secret-editor', email='private-editor@example.test')
        cls.viewer = users.create_user('secret-viewer', email='private-viewer@example.test')
        cls.inactive_member = users.create_user(
            'secret-inactive-member', email='inactive-member@example.test', is_active=False,
        )
        cls.outsider = users.create_user('collab-outsider', email='outsider@example.test')
        cls.staff = users.create_user('collab-staff', is_staff=True)
        cls.candidate = users.create_user('collab-candidate', email='candidate@example.test')
        cls.inactive_candidate = users.create_user(
            'collab-inactive-candidate', email='inactive-candidate@example.test', is_active=False,
        )
        cls.survey = Survey.objects.create(title='Collaborator management', creator=cls.creator)
        cls.other_survey = Survey.objects.create(title='Other survey', creator=cls.outsider)
        for user, role in (
            (cls.coowner, SurveyCollaborator.ROLE_OWNER),
            (cls.editor, SurveyCollaborator.ROLE_EDITOR),
            (cls.viewer, SurveyCollaborator.ROLE_VIEWER),
            (cls.inactive_member, SurveyCollaborator.ROLE_VIEWER),
        ):
            SurveyCollaborator.objects.create(survey=cls.survey, user=user, role=role)
        cls.foreign_membership = SurveyCollaborator.objects.create(
            survey=cls.other_survey, user=cls.candidate, role=SurveyCollaborator.ROLE_OWNER,
        )

    def setUp(self):
        self.url = reverse('surveys:survey_collaborators', args=[self.survey.pk])
        self.detail_url = reverse('surveys:survey_detail', args=[self.survey.pk])
        self.client.force_login(self.creator)
        self.mail = self.enterContext(patch(
            'django.core.mail.send_mail',
            side_effect=AssertionError('Collaborator management must not send email'),
        ))
        self.take_mail = self.enterContext(patch(
            'surveys.views.take.send_mail',
            side_effect=AssertionError('Collaborator management must not send email'),
        ))

    def tearDown(self):
        self.mail.assert_not_called()
        self.take_mail.assert_not_called()

    def snapshot(self):
        return {
            'memberships': list(SurveyCollaborator.objects.order_by('pk').values()),
            'surveys': list(Survey.objects.order_by('pk').values()),
            'responses': list(Response.objects.order_by('pk').values()),
            'attachments': list(ResponseAttachment.objects.order_by('pk').values()),
        }

    def membership(self, user):
        return SurveyCollaborator.objects.get(survey=self.survey, user=user)

    def listed_ids(self, response):
        return [item.pk for item in response.context['collaborators']]

    def assert_manager_redirect(self, response, query=None):
        self.assertEqual(response.status_code, 302)
        location = urlsplit(response['Location'])
        self.assertEqual(location.path, self.url)
        self.assertEqual(location.netloc, '')
        self.assertEqual(parse_qs(location.query), {} if query is None else query)

    def assert_invalid_add(self, payload, field='user'):
        before = self.snapshot()
        response = self.client.post(self.url, {'action': 'add', **payload})
        self.assertEqual(response.status_code, 400)
        self.assertTemplateUsed(response, 'surveys/survey_management/survey_collaborators.html')
        form = response.context['add_form']
        self.assertTrue(form.is_bound)
        self.assertIn(field, form.errors)
        self.assertEqual(form['user'].value(), payload.get('user'))
        if 'role' in payload:
            self.assertEqual(form['role'].value(), payload['role'])
        self.assertEqual(self.snapshot(), before)
        return response

    def add_members(self, entries):
        memberships = []
        for username, email, role in entries:
            user = get_user_model().objects.create_user(username=username, email=email)
            memberships.append(SurveyCollaborator.objects.create(
                survey=self.survey, user=user, role=role,
            ))
        return memberships

    def test_anonymous_get_and_post_redirect_to_login_without_revealing_roster(self):
        self.client.logout()
        before = self.snapshot()
        for method in ('get', 'post'):
            with self.subTest(method=method):
                response = self.client.get(self.url) if method == 'get' else self.client.post(
                    self.url, {'action': 'add', 'user': self.candidate.username, 'role': 'owner'},
                )
                self.assertEqual(response.status_code, 302)
                location = urlsplit(response['Location'])
                self.assertEqual(location.path, reverse('surveys:login'))
                self.assertEqual(parse_qs(location.query).get('next'), [self.url])
                self.assertNotIn(self.coowner.username.encode(), response.content)
                self.assertEqual(self.snapshot(), before)

    def test_editor_viewer_outsider_and_staff_cannot_read_or_mutate_roster(self):
        target = self.membership(self.coowner)
        for actor in (self.editor, self.viewer, self.outsider, self.staff):
            self.client.force_login(actor)
            for payload in (
                None,
                {'action': 'add', 'user': self.candidate.username, 'role': 'owner'},
                {'action': 'update', 'collab_id': target.pk, 'role': 'viewer'},
                {'action': 'remove', 'collab_id': target.pk},
            ):
                with self.subTest(actor=actor.username, payload=payload):
                    before = self.snapshot()
                    response = self.client.get(self.url) if payload is None else self.client.post(
                        self.url, payload,
                    )
                    self.assertRedirects(response, self.detail_url, fetch_redirect_response=False)
                    for private_value in (self.coowner.username, self.coowner.email, self.viewer.email):
                        self.assertNotIn(private_value.encode(), response.content)
                    self.assertEqual(self.snapshot(), before)

    def test_manager_only_accepts_get_and_post(self):
        before = self.snapshot()
        for actor in (self.creator, self.coowner):
            self.client.force_login(actor)
            for method in ('PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS'):
                with self.subTest(actor=actor.username, method=method):
                    response = self.client.generic(method, self.url)
                    self.assertEqual(response.status_code, 405)
                    self.assertEqual(set(response['Allow'].split(', ')), {'GET', 'POST'})
                    self.assertEqual(self.snapshot(), before)

    def test_deleted_survey_returns_404_for_authenticated_get_and_post(self):
        Survey.objects.filter(pk=self.survey.pk).update(is_deleted=True, is_active=False)
        before = self.snapshot()
        for actor in (self.creator, self.coowner, self.editor, self.viewer, self.outsider, self.staff):
            self.client.force_login(actor)
            for method in ('get', 'post'):
                with self.subTest(actor=actor.username, method=method):
                    response = getattr(self.client, method)(self.url, {
                        'action': 'remove', 'collab_id': self.membership(self.viewer).pk,
                    })
                    self.assertEqual(response.status_code, 404)
                    self.assertNotIn(self.coowner.email.encode(), response.content)
                    self.assertEqual(self.snapshot(), before)

    def test_creator_is_always_visible_without_creating_membership_on_get(self):
        self.assertFalse(SurveyCollaborator.objects.filter(survey=self.survey, user=self.creator).exists())
        before = self.snapshot()
        for actor in (self.creator, self.coowner):
            self.client.force_login(actor)
            with self.subTest(actor=actor.username):
                response = self.client.get(self.url)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, self.creator.username)
                self.assertContains(response, self.creator.email)
                self.assertFalse(response.context['add_form'].is_bound)
                self.assertEqual(response.context['add_form'].fields['user'].max_length, 254)
                self.assertEqual(response.context['total_collaborators'], 4)
                self.assertEqual(response.context['result_count'], 4)
                self.assertEqual(response.context['page_obj'].paginator.per_page, 12)
                self.assertEqual(self.snapshot(), before)

    def test_creator_membership_is_excluded_from_rows_and_counts_even_with_filters(self):
        creator_membership = SurveyCollaborator.objects.create(
            survey=self.survey, user=self.creator, role=SurveyCollaborator.ROLE_OWNER,
        )
        before = self.snapshot()
        for query, expected_count in (
            ({}, 4), ({'q': self.creator.username}, 0), ({'role': 'owner'}, 1),
        ):
            with self.subTest(query=query):
                response = self.client.get(self.url, query)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, self.creator.username)
                self.assertNotIn(creator_membership.pk, self.listed_ids(response))
                self.assertEqual(response.context['total_collaborators'], 4)
                self.assertEqual(response.context['result_count'], expected_count)
                self.assertEqual(self.snapshot(), before)

    def test_pagination_uses_role_priority_then_username_and_stable_page_membership(self):
        roles = ('viewer', 'editor', 'owner')
        self.add_members([
            (f'page-user-{index:02d}', f'page-{index}@example.test', roles[index % 3])
            for index in reversed(range(25))
        ])
        expected = sorted(
            SurveyCollaborator.objects.filter(survey=self.survey).select_related('user'),
            key=lambda item: ({'owner': 0, 'editor': 1, 'viewer': 2}[item.role], item.user.username, item.pk),
        )
        expected_ids = [item.pk for item in expected]
        before = self.snapshot()
        seen = []
        for page in (1, 2, 3):
            response = self.client.get(self.url, {'page': page})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.context['page_obj'].number, page)
            self.assertEqual(response.context['page_obj'].paginator.count, 29)
            self.assertEqual(self.listed_ids(response), expected_ids[(page - 1) * 12:page * 12])
            seen.extend(self.listed_ids(response))
        self.assertEqual(seen, expected_ids)
        self.assertEqual(self.listed_ids(self.client.get(self.url, {'page': 2})), expected_ids[12:24])
        self.assertEqual(self.snapshot(), before)

    def test_query_matches_username_or_email_case_insensitively_and_combines_with_role(self):
        matching = self.add_members([
            ('Needle-owner', 'ordinary-owner@example.test', 'owner'),
            ('ordinary-editor', 'NEEDLE-editor@example.test', 'editor'),
            ('needle-viewer', 'ordinary-viewer@example.test', 'viewer'),
        ])
        self.add_members([('unmatched-viewer', 'unmatched@example.test', 'viewer')])
        for role in ('all', 'owner', 'editor', 'viewer', 'invalid-role'):
            with self.subTest(role=role):
                response = self.client.get(self.url, {'q': '  nEeDlE  ', 'role': role})
                self.assertEqual(response.status_code, 200)
                expected_role = role if role in ('owner', 'editor', 'viewer') else 'all'
                expected = [item.pk for item in matching if expected_role == 'all' or item.role == expected_role]
                self.assertEqual(self.listed_ids(response), expected)
                self.assertEqual(response.context['search_query'], 'nEeDlE')
                self.assertEqual(response.context['role_filter'], expected_role)
                self.assertEqual(response.context['result_count'], len(expected))
                self.assertEqual(response.context['total_collaborators'], 8)
                self.assertNotIn(self.foreign_membership.pk, self.listed_ids(response))

    def test_search_query_is_trimmed_and_capped_at_200_characters(self):
        query = 'x' * 200
        target = self.add_members([('long-query-target', query + '@example.test', 'viewer')])[0]
        response = self.client.get(self.url, {'q': '  ' + query + 'y  '})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['search_query'], query)
        self.assertEqual(self.listed_ids(response), [target.pk])
        self.assertEqual(parse_qs(response.context['pagination_query']).get('q'), [query])

    def test_filtered_counts_and_pagination_links_preserve_normalized_filters(self):
        self.add_members([
            (f'group-editor-{index:02d}', f'group-editor-{index}@example.test', 'editor')
            for index in range(13)
        ] + [('group-owner', 'group-owner@example.test', 'owner')])
        response = self.client.get(self.url, {'q': '  GROUP  ', 'role': 'editor', 'page': 1})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['total_collaborators'], 18)
        self.assertEqual(response.context['result_count'], 13)
        self.assertEqual(len(self.listed_ids(response)), 12)
        query = parse_qs(response.context['pagination_query'])
        self.assertEqual(query, {'q': ['GROUP'], 'role': ['editor']})
        links = _CollaboratorLinks()
        links.feed(response.content.decode())
        page_links = [parse_qs(urlsplit(href).query) for href in links.hrefs if 'page=' in href]
        self.assertTrue(any(item.get('page') == ['2'] and item.get('q') == ['GROUP']
                            and item.get('role') == ['editor'] for item in page_links))
        second = self.client.get(self.url, {'q': 'GROUP', 'role': 'editor', 'page': 2})
        self.assertEqual(len(self.listed_ids(second)), 1)
        self.assertEqual(second.context['result_count'], 13)

    def test_add_uses_trimmed_exact_username_before_matching_any_email(self):
        exact = get_user_model().objects.create_user('ExactCandidate', email='exact@example.test')
        email_collision = get_user_model().objects.create_user('email-collision', email=exact.username)
        response = self.client.post(self.url, {
            'action': 'add', 'user': '  ExactCandidate  ', 'role': 'editor',
        })
        self.assert_manager_redirect(response)
        self.assertEqual(self.membership(exact).role, 'editor')
        self.assertFalse(SurveyCollaborator.objects.filter(survey=self.survey, user=email_collision).exists())

    def test_add_uses_case_insensitive_email_and_defaults_missing_role_to_viewer(self):
        response = self.client.post(self.url, {
            'action': 'add', 'user': '  CANDIDATE@EXAMPLE.TEST  ',
        })
        self.assert_manager_redirect(response)
        self.assertEqual(self.membership(self.candidate).role, 'viewer')

    def test_add_role_error_selects_viewer_for_retry_and_user_errors_keep_valid_role(self):
        response = self.assert_invalid_add({
            'user': self.candidate.username, 'role': 'administrator',
        }, field='role')
        selection = _AddRoleSelection()
        selection.feed(response.content.decode())
        self.assertEqual(selection.selected_values, ['viewer'])
        self.assertFalse(SurveyCollaborator.objects.filter(survey=self.survey, user=self.candidate).exists())

        retry = self.client.post(self.url, {
            'action': 'add', 'user': response.context['add_form']['user'].value(),
            'role': selection.selected_values[0],
        })
        self.assert_manager_redirect(retry)
        self.assertEqual(self.membership(self.candidate).role, 'viewer')

        for role in ('editor', 'owner'):
            with self.subTest(valid_role=role):
                response = self.assert_invalid_add({'user': 'unknown-selected-role', 'role': role})
                self.assertNotIn('role', response.context['add_form'].errors)
                selection = _AddRoleSelection()
                selection.feed(response.content.decode())
                self.assertEqual(selection.selected_values, [role])

    def test_add_rejects_empty_unknown_or_overlong_identifier_with_bound_errors(self):
        for identifier in ('', '   ', '  unknown-user  ', 'x' * 255):
            with self.subTest(identifier=identifier):
                self.assert_invalid_add({'user': identifier, 'role': 'editor'})

    def test_add_rejects_ambiguous_email_without_selecting_or_exposing_an_account(self):
        first = get_user_model().objects.create_user('ambiguous-first', email='duplicate@example.test')
        second = get_user_model().objects.create_user('ambiguous-second', email='DUPLICATE@example.test')
        response = self.assert_invalid_add({'user': 'Duplicate@Example.Test', 'role': 'editor'})
        for account in (first, second):
            self.assertNotContains(response, account.username, status_code=400)
            self.assertFalse(SurveyCollaborator.objects.filter(survey=self.survey, user=account).exists())

    def test_add_rejects_inactive_account_existing_membership_and_creator_without_overwrite(self):
        for account in (self.inactive_candidate, self.coowner, self.editor, self.creator):
            with self.subTest(account=account.username):
                self.assert_invalid_add({'user': account.username, 'role': 'viewer'})
        self.assertEqual(self.membership(self.coowner).role, 'owner')
        self.assertEqual(self.membership(self.editor).role, 'editor')
        self.assertFalse(SurveyCollaborator.objects.filter(survey=self.survey, user=self.creator).exists())

    def test_invalid_role_or_action_returns_400_without_mutation(self):
        for role in ('administrator', 'OWNER'):
            with self.subTest(action='add', role=role):
                self.assert_invalid_add({'user': self.candidate.username, 'role': role}, field='role')
        target = self.membership(self.viewer)
        for payload in (
            {'action': 'update', 'collab_id': target.pk, 'role': 'administrator'},
            {'action': 'update', 'collab_id': target.pk},
            {'action': ''}, {'action': 'unknown'}, {},
        ):
            with self.subTest(payload=payload):
                before = self.snapshot()
                response = self.client.post(self.url, payload)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(self.snapshot(), before)

    def test_update_remove_missing_invalid_or_foreign_membership_id_returns_404(self):
        for action in ('update', 'remove'):
            for membership_id in (None, '', 'invalid', '-1', '0', '1.5',
                                  '999999999999999999999999999', self.foreign_membership.pk):
                with self.subTest(action=action, membership_id=membership_id):
                    payload = {'action': action, 'role': 'editor'}
                    if membership_id is not None:
                        payload['collab_id'] = membership_id
                    before = self.snapshot()
                    response = self.client.post(self.url, payload)
                    self.assertEqual(response.status_code, 404)
                    self.assertEqual(self.snapshot(), before)

    def test_creator_membership_cannot_be_updated_or_removed_by_any_owner(self):
        creator_membership = SurveyCollaborator.objects.create(
            survey=self.survey, user=self.creator, role='owner',
        )
        before = self.snapshot()
        for actor in (self.creator, self.coowner):
            self.client.force_login(actor)
            for action in ('update', 'remove'):
                with self.subTest(actor=actor.username, action=action):
                    response = self.client.post(self.url, {
                        'action': action, 'collab_id': creator_membership.pk, 'role': 'viewer',
                    })
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(self.snapshot(), before)

    def test_creator_and_coowner_can_add_change_and_remove_noncreator_memberships(self):
        for actor, target in ((self.creator, self.outsider), (self.coowner, self.staff)):
            self.client.force_login(actor)
            with self.subTest(actor=actor.username):
                response = self.client.post(self.url, {
                    'action': 'add', 'user': target.username, 'role': 'owner',
                })
                self.assert_manager_redirect(response)
                membership = self.membership(target)
                self.assertEqual(membership.role, 'owner')
                response = self.client.post(self.url, {
                    'action': 'update', 'collab_id': membership.pk, 'role': 'editor',
                })
                self.assert_manager_redirect(response)
                membership.refresh_from_db()
                self.assertEqual(membership.role, 'editor')
                response = self.client.post(self.url, {'action': 'remove', 'collab_id': membership.pk})
                self.assert_manager_redirect(response)
                self.assertFalse(SurveyCollaborator.objects.filter(pk=membership.pk).exists())
        self.survey.refresh_from_db()
        self.assertEqual(self.survey.creator_id, self.creator.pk)

    def test_creator_can_remove_only_stored_coowner_because_creator_remains_owner(self):
        target = self.membership(self.coowner)
        self.assertEqual(SurveyCollaborator.objects.filter(survey=self.survey, role='owner').count(), 1)
        response = self.client.post(self.url, {'action': 'remove', 'collab_id': target.pk})
        self.assert_manager_redirect(response)
        self.assertFalse(SurveyCollaborator.objects.filter(pk=target.pk).exists())
        self.assertFalse(SurveyCollaborator.objects.filter(survey=self.survey, user=self.creator).exists())
        self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_coowner_self_downgrade_or_removal_redirects_to_detail_and_revokes_manager_access(self):
        for action in ('update', 'remove'):
            with self.subTest(action=action):
                membership, _ = SurveyCollaborator.objects.update_or_create(
                    survey=self.survey, user=self.coowner, defaults={'role': 'owner'},
                )
                self.client.force_login(self.coowner)
                response = self.client.post(self.url, {
                    'action': action, 'collab_id': membership.pk, 'role': 'viewer',
                    'next': 'https://example.invalid/redirect',
                })
                self.assertRedirects(response, self.detail_url, fetch_redirect_response=False)
                if action == 'update':
                    membership.refresh_from_db()
                    self.assertEqual(membership.role, 'viewer')
                else:
                    self.assertFalse(SurveyCollaborator.objects.filter(pk=membership.pk).exists())
                self.assertRedirects(self.client.get(self.url), self.detail_url, fetch_redirect_response=False)

    def test_inactive_membership_cannot_change_role_but_can_be_removed(self):
        membership = self.membership(self.inactive_member)
        before = self.snapshot()
        response = self.client.post(self.url, {
            'action': 'update', 'collab_id': membership.pk, 'role': 'editor',
        })
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.snapshot(), before)
        response = self.client.post(self.url, {'action': 'remove', 'collab_id': membership.pk})
        self.assert_manager_redirect(response)
        self.assertFalse(SurveyCollaborator.objects.filter(pk=membership.pk).exists())

    def test_success_redirect_preserves_only_normalized_get_filters_and_ignores_next(self):
        self.add_members([
            (f'Needle-Team-{index:02d}', f'redirect-{index}@example.test', 'editor')
            for index in range(13)
        ])
        query = {'q': '  Needle-Team  ', 'role': 'editor', 'page': '2',
                 'next': 'https://example.invalid/redirect', 'unexpected': 'discard'}
        url = self.url + '?' + urlencode(query)
        expected_query = {'q': ['Needle-Team'], 'role': ['editor'], 'page': ['2']}
        response = self.client.post(url, {
            'action': 'add', 'user': self.candidate.username, 'role': 'viewer',
            'next': 'https://example.invalid/other',
        })
        self.assert_manager_redirect(response, expected_query)
        membership = self.membership(self.candidate)
        for action in ('update', 'remove'):
            with self.subTest(action=action):
                response = self.client.post(url, {
                    'action': action, 'collab_id': membership.pk, 'role': 'editor',
                    'next': 'https://example.invalid/other',
                })
                self.assert_manager_redirect(response, expected_query)

    def test_post_requires_csrf_token_for_add_update_and_remove(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.creator)
        before = self.snapshot()
        for payload in (
            {'action': 'add', 'user': self.candidate.username, 'role': 'editor'},
            {'action': 'update', 'collab_id': self.membership(self.viewer).pk, 'role': 'editor'},
            {'action': 'remove', 'collab_id': self.membership(self.viewer).pk},
        ):
            with self.subTest(action=payload['action']):
                response = client.post(self.url, payload)
                self.assertEqual(response.status_code, 403)
                self.assertEqual(self.snapshot(), before)
