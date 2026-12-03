from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs

from django.contrib.auth.models import User
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from .models import Question, Response, Survey, SurveyCollaborator


class SurveyListTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user('list-owner')
        cls.other = User.objects.create_user('other-owner')

    def setUp(self):
        self.client.force_login(self.user)
        self.url = reverse('surveys:survey_list')

    def create_survey(self, title='Khảo sát', **kwargs):
        return Survey.objects.create(title=title, creator=self.user, **kwargs)

    def test_login_is_required(self):
        self.client.logout()
        response = self.client.get(self.url)
        self.assertRedirects(response, f"{reverse('surveys:login')}?next={self.url}")

    def test_only_owned_or_shared_non_deleted_surveys_are_listed(self):
        owned = self.create_survey('Owned')
        # A creator can also have a collaborator entry without duplicating the card.
        SurveyCollaborator.objects.create(survey=owned, user=self.user, role='owner')
        shared = Survey.objects.create(title='Shared', creator=self.other)
        SurveyCollaborator.objects.create(survey=shared, user=self.user, role='viewer')
        self.create_survey('Deleted', is_deleted=True)
        Survey.objects.create(title='Private', creator=self.other)

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual({s.pk for s in response.context['surveys']}, {owned.pk, shared.pk})
        self.assertEqual(response.context['result_count'], 2)
        self.assertNotContains(response, '>Private<')

    def test_counts_do_not_multiply_and_actions_match_roles(self):
        for role in ('owner', 'editor', 'viewer'):
            survey = Survey.objects.create(title=f'Shared {role}', creator=self.other)
            SurveyCollaborator.objects.create(survey=survey, user=self.user, role=role)
            Question.objects.create(survey=survey, text='A')
            Question.objects.create(survey=survey, text='B')
            for _ in range(3):
                Response.objects.create(survey=survey)

        response = self.client.get(self.url)

        for survey in response.context['surveys']:
            with self.subTest(role=survey.access.role):
                self.assertEqual(survey.question_count, 2)
                self.assertEqual(survey.response_count, 3)
                delete_url = reverse('surveys:survey_delete', args=[survey.pk])
                if survey.access.is_owner:
                    self.assertContains(response, delete_url)
                else:
                    self.assertNotContains(response, delete_url)
                self.assertEqual(survey.access.can_edit, survey.access.role != 'viewer')

    def test_search_matches_title_and_description_without_exposing_private_surveys(self):
        first = self.create_survey('Feedback & Review')
        second = self.create_survey('Another', description='feedback & review from customers')
        self.create_survey('Unrelated')
        Survey.objects.create(title='Feedback & Review private', creator=self.other)

        response = self.client.get(self.url, {'q': '  Feedback & Review  '})

        self.assertEqual({s.pk for s in response.context['surveys']}, {first.pk, second.pk})
        self.assertEqual(response.context['search_query'], 'Feedback & Review')
        self.assertEqual(parse_qs(response.context['pagination_query'])['q'], ['Feedback & Review'])

    def test_statuses_reflect_submission_availability_and_filter_exclusively(self):
        now = timezone.now()
        surveys = {
            'draft': self.create_survey('Draft', is_active=False, expires_at=now - timedelta(days=1)),
            'scheduled': self.create_survey('Scheduled', starts_at=now + timedelta(days=1)),
            'expired': self.create_survey('Expired', expires_at=now - timedelta(seconds=1)),
            'full': self.create_survey('Full', max_responses=1),
            'active': self.create_survey('Active', starts_at=now, expires_at=now),
        }
        Response.objects.create(survey=surveys['full'])
        with patch('surveys.views.survey.timezone.now', return_value=now):
            for status, survey in surveys.items():
                with self.subTest(status=status):
                    response = self.client.get(self.url, {'status': status})
                    self.assertEqual([s.pk for s in response.context['surveys']], [survey.pk])
                    self.assertEqual(response.context['surveys'][0].management_status, status)

    def test_pagination_keeps_search_status_and_sort(self):
        for index in range(15):
            self.create_survey(f'Feedback {index:02}', is_active=False)
        response = self.client.get(self.url, {
            'q': 'Feedback', 'status': 'draft', 'sort': 'title', 'page': 2,
        })

        self.assertEqual(response.context['result_count'], 15)
        self.assertEqual(len(response.context['surveys']), 3)
        self.assertEqual([s.title for s in response.context['surveys']], [f'Feedback {i}' for i in range(12, 15)])
        self.assertEqual(parse_qs(response.context['pagination_query']), {
            'q': ['Feedback'], 'status': ['draft'], 'sort': ['title'],
        })
        self.assertTrue(response.context['is_paginated'])
        self.assertContains(response, 'page=1')

    def test_invalid_query_parameters_fall_back_and_pages_remain_usable(self):
        survey = self.create_survey()
        response = self.client.get(self.url, {'status': 'unknown', 'sort': '-password', 'page': 'bad'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['status_filter'], 'all')
        self.assertEqual(response.context['sort_order'], 'newest')
        self.assertEqual(response.context['surveys'][0].pk, survey.pk)
        for page in ('0', '-1', '9999'):
            with self.subTest(page=page):
                self.assertEqual(self.client.get(self.url, {'page': page}).status_code, 200)

    def test_sort_by_response_count_and_stable_creation_order(self):
        first = self.create_survey('Alpha')
        second = self.create_survey('Beta')
        Response.objects.create(survey=first)
        for sort, expected in (
            ('responses', [first.pk, second.pk]),
            ('newest', [second.pk, first.pk]),
            ('oldest', [first.pk, second.pk]),
        ):
            with self.subTest(sort=sort):
                response = self.client.get(self.url, {'sort': sort})
                self.assertEqual([s.pk for s in response.context['surveys']], expected)

    def test_query_count_stays_bounded_as_cards_are_added(self):
        self.create_survey('First')
        with CaptureQueriesContext(connection) as small_page_queries:
            self.client.get(self.url)
        for index in range(11):
            self.create_survey(f'More {index}')
        with CaptureQueriesContext(connection) as full_page_queries:
            self.client.get(self.url)
        self.assertEqual(len(full_page_queries), len(small_page_queries))
        self.assertLessEqual(len(full_page_queries), 5)
