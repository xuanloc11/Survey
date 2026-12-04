from datetime import datetime, timedelta, timezone as datetime_timezone
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils.html import escape

from .models import Question, Response, ResponseAttachment, Survey, SurveyCollaborator
from .response_access import ANONYMOUS_RECEIPTS_KEY
from .tokens import make_survey_token


@override_settings(TIME_ZONE='UTC')
class BuilderStatisticsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.owner = users.create_user('builder-stats-owner')
        cls.coowner = users.create_user('builder-stats-coowner')
        cls.editor = users.create_user('builder-stats-editor')
        cls.viewer = users.create_user('builder-stats-viewer')
        cls.outsider = users.create_user('builder-stats-outsider')
        cls.respondent = users.create_user('builder-stats-respondent')
        cls.survey = Survey.objects.create(creator=cls.owner, title='Builder statistics')
        cls.other_survey = Survey.objects.create(creator=cls.outsider, title='Other statistics')
        for user, role in ((cls.coowner, 'owner'), (cls.editor, 'editor'), (cls.viewer, 'viewer')):
            SurveyCollaborator.objects.create(survey=cls.survey, user=user, role=role)
        cls.single = Question.objects.create(
            survey=cls.survey, text='Single choice', question_type='single', order=20,
            options=['Blue', 'Green'],
        )
        cls.multiple = Question.objects.create(
            survey=cls.survey, text='Multiple choices', question_type='multiple', order=10,
            options=['Web', 'Mobile'],
        )
        cls.text = Question.objects.create(survey=cls.survey, text='Text answer', question_type='text', order=10)
        cls.upload = Question.objects.create(survey=cls.survey, text='First upload', question_type='upload', order=30)
        cls.second_upload = Question.objects.create(
            survey=cls.survey, text='Second upload', question_type='upload', order=40,
        )
        cls.structural = [Question.objects.create(
            survey=cls.survey, text=f'Structural {kind}', question_type=kind, order=index,
        ) for index, kind in enumerate(('section', 'description', 'image', 'video'), 1)]
        cls.other_upload = Question.objects.create(
            survey=cls.other_survey, text='Other survey upload', question_type='upload', order=1,
        )
        cls.submitted_at = datetime(2026, 12, 4, 12, tzinfo=datetime_timezone.utc)

    def setUp(self):
        self.client.force_login(self.owner)
        self.url = reverse('surveys:survey_detail_token', args=[make_survey_token(self.survey.pk)])
        self.results_url = reverse('surveys:survey_results', args=[self.survey.pk])
        storage = ResponseAttachment._meta.get_field('file').storage
        self.enterContext(patch.object(storage, 'url', side_effect=lambda name: f'/media/{name}'))

    def create_response(self, data, *, survey=None, at=None):
        response = Response.objects.create(
            survey=survey or self.survey, respondent=self.respondent, response_data=data,
        )
        submitted_at = at or self.submitted_at
        Response.objects.filter(pk=response.pk).update(submitted_at=submitted_at)
        response.submitted_at = submitted_at
        return response

    def attach(self, response, *, question=None, name='sample.png', at=None):
        question = question or self.upload
        attachment = ResponseAttachment.objects.create(
            response=response, question=question,
            file=f'builder-tests/{response.pk}/{question.pk}/{name}',
            original_name=name, content_type='image/png',
        )
        uploaded_at = at or self.submitted_at
        ResponseAttachment.objects.filter(pk=attachment.pk).update(uploaded_at=uploaded_at)
        attachment.uploaded_at = uploaded_at
        return attachment

    def page_stats(self, response=None):
        response = response or self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        return {stat['question'].pk: stat for stat in response.context['stats']}

    def assert_choices(self, stat, expected, *, total, answered, selected):
        self.assertEqual((stat['total'], stat['total_answered'], stat['total_selected']), (total, answered, selected))
        self.assertEqual(stat['has_historical_choices'], any(row[3] for row in expected))
        self.assertEqual(stat['choices'], [{
            'option': option, 'label': option or '(Lựa chọn trống)', 'index': index,
            'count': count, 'percentage': percentage, 'is_historical': historical,
        } for index, (option, count, percentage, historical) in enumerate(expected)])

    def normalized_stats(self, response):
        self.assertEqual(response.status_code, 200)
        result = []
        for stat in response.context['stats']:
            normalized = {key: value for key, value in stat.items() if key not in ('question', 'attachments')}
            normalized['question_id'] = stat['question'].pk
            if 'attachments' in stat:
                normalized['attachment_ids'] = [attachment.pk for attachment in stat['attachments']]
            result.append(normalized)
        return result

    def test_builder_includes_historical_single_choices_in_selection_denominator(self):
        for value in ('Blue', 'Removed choice', 'Removed choice'):
            Response.objects.create(survey=self.survey, response_data={str(self.single.pk): value})
        Response.objects.create(survey=self.survey, response_data={})
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        stat = next(stat for stat in response.context['stats'] if stat['question'].pk == self.single.pk)
        self.assertEqual([choice['option'] for choice in stat['choices']], ['Blue', 'Green', 'Removed choice'])
        self.assertEqual([choice['percentage'] for choice in stat['choices']], [33.3, 0.0, 66.7])
        self.assert_choices(stat, [
            ('Blue', 1, 33.3, False), ('Green', 0, 0.0, False), ('Removed choice', 2, 66.7, True),
        ], total=4, answered=3, selected=3)

    def test_duplicate_current_labels_are_merged_without_inflating_totals(self):
        Question.objects.filter(pk=self.single.pk).update(options=['Blue', 'Blue', 'Green', '', 'Blue'])
        Question.objects.filter(pk=self.multiple.pk).update(options=['Web', 'Web', 'Mobile', ''])
        self.create_response({str(self.single.pk): 'Blue', str(self.multiple.pk): ['Web', 'Web', 'Mobile']})
        self.create_response({str(self.single.pk): 'Green', str(self.multiple.pk): ['Web']})
        stats = self.page_stats()
        self.assert_choices(stats[self.single.pk], [
            ('Blue', 1, 50.0, False), ('Green', 1, 50.0, False), ('', 0, 0.0, False),
        ], total=2, answered=2, selected=2)
        self.assert_choices(stats[self.multiple.pk], [
            ('Web', 2, 66.7, False), ('Mobile', 1, 33.3, False), ('', 0, 0.0, False),
        ], total=2, answered=2, selected=3)

    def test_multiple_percentages_use_unique_saved_selections_including_historical_labels(self):
        for values in (['Web', 'Removed', 'Removed'], ['Removed', 'Old', 'Old'], ['Web', 'Web'], []):
            self.create_response({str(self.multiple.pk): values})
        self.assert_choices(self.page_stats()[self.multiple.pk], [
            ('Web', 2, 40.0, False), ('Mobile', 0, 0.0, False),
            ('Old', 1, 20.0, True), ('Removed', 2, 40.0, True),
        ], total=4, answered=3, selected=5)

    def test_non_dict_response_json_is_ignored_without_crashing_or_losing_total_responses(self):
        for value in ([], [str(self.text.pk)], str(self.text.pk), 12, True, False):
            self.create_response(value)
        self.create_response({str(self.text.pk): 'Valid text', str(self.single.pk): 'Blue'})
        response = self.client.get(self.url)
        stats = self.page_stats(response)
        self.assertEqual(response.context['total_responses'], 7)
        self.assertEqual(stats[self.text.pk]['answers'], ['Valid text'])
        self.assertEqual(stats[self.text.pk]['total'], 1)
        self.assert_choices(stats[self.single.pk], [
            ('Blue', 1, 100.0, False), ('Green', 0, 0.0, False),
        ], total=7, answered=1, selected=1)

    def test_nested_and_wrong_answer_types_are_ignored_and_multiple_keeps_only_string_labels(self):
        for value in (None, True, 0, {}, {'nested': 'Blue'}):
            self.create_response({str(self.text.pk): value, str(self.single.pk): value, str(self.multiple.pk): value})
        self.create_response({str(self.single.pk): ['Blue'], str(self.multiple.pk): 'Web', str(self.text.pk): []})
        self.create_response({
            str(self.multiple.pk): ['Web', None, {}, [], False, 1, 'Historical', 'Historical', ''],
        })
        stats = self.page_stats()
        self.assertEqual(stats[self.text.pk]['total'], 0)
        self.assertEqual(stats[self.text.pk]['answers'], [])
        self.assert_choices(stats[self.single.pk], [
            ('Blue', 0, 0.0, False), ('Green', 0, 0.0, False),
        ], total=7, answered=0, selected=0)
        self.assert_choices(stats[self.multiple.pk], [
            ('Web', 1, 33.3, False), ('Mobile', 0, 0.0, False),
            ('', 1, 33.3, True), ('Historical', 1, 33.3, True),
        ], total=7, answered=1, selected=3)

    def test_current_order_then_sorted_historical_labels_matches_results_for_both_sorts(self):
        self.survey.questions.filter(pk__in=[self.single.pk, self.multiple.pk]).update(options=['z', 'Zulu', 'z'])
        for label in ('z', 'alpha', 'Alpha', 'ä', 'Beta', 'beta', 'a'):
            self.create_response({str(self.single.pk): label, str(self.multiple.pk): [label]})
        builder = self.client.get(self.url)
        stats = self.page_stats(builder)
        expected = ['z', 'Zulu', 'a', 'Alpha', 'alpha', 'Beta', 'beta', 'ä']
        for question in (self.single, self.multiple):
            self.assertEqual([choice['option'] for choice in stats[question.pk]['choices']], expected)
        for sort in ('newest', 'oldest'):
            with self.subTest(sort=sort):
                results = self.client.get(self.results_url, {'sort': sort})
                self.assertEqual(self.normalized_stats(builder), self.normalized_stats(results))

    def test_empty_and_whitespace_saved_labels_keep_raw_values_and_empty_display_label(self):
        for value in ('', ' ', '\t'):
            self.create_response({str(self.single.pk): value})
        response = self.client.get(self.url)
        self.assert_choices(self.page_stats(response)[self.single.pk], [
            ('Blue', 0, 0.0, False), ('Green', 0, 0.0, False),
            ('', 1, 33.3, True), ('\t', 1, 33.3, True), (' ', 1, 33.3, True),
        ], total=3, answered=3, selected=3)
        self.assertContains(response, '(Lựa chọn trống)')

    def test_question_count_and_statistics_exclude_display_blocks_but_keep_editor_questions(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['question_count'], 5)
        self.assertEqual(len(response.context['questions']), 9)
        self.assertEqual([stat['question'].pk for stat in response.context['stats']], [
            self.multiple.pk, self.text.pk, self.single.pk, self.upload.pk, self.second_upload.pk,
        ])
        for structural in self.structural:
            self.assertIn(structural.pk, [question.pk for question in response.context['questions']])
            self.assertNotIn(structural.pk, self.page_stats(response))

    def test_attachment_count_is_the_sum_of_all_upload_stat_totals(self):
        first = self.create_response({})
        second = self.create_response({})
        self.attach(first)
        self.attach(second)
        self.attach(first, question=self.second_upload)
        response = self.client.get(self.url)
        stats = self.page_stats(response)
        self.assertEqual(stats[self.upload.pk]['total'], 2)
        self.assertEqual(stats[self.second_upload.pk]['total'], 1)
        self.assertEqual(response.context['attachment_count'], 3)
        self.assertEqual(response.context['attachment_count'], sum(
            stat['total'] for stat in stats.values() if stat['type'] == 'upload'
        ))

    def test_text_samples_are_ten_newest_with_descending_pk_for_tied_timestamps(self):
        for index in range(12):
            self.create_response({str(self.text.pk): f'Text sample {index:02}'})
        self.create_response({str(self.text.pk): 'Older row created last'}, at=self.submitted_at - timedelta(days=1))
        response = self.client.get(self.url)
        stat = self.page_stats(response)[self.text.pk]
        self.assertEqual(stat['total'], 13)
        self.assertEqual(stat['answers'], [f'Text sample {index:02}' for index in range(11, 1, -1)])
        results = self.client.get(self.results_url, {'sort': 'oldest', 'page': 2})
        self.assertEqual(stat['answers'], self.page_stats(results)[self.text.pk]['answers'])

    def test_upload_samples_are_ten_newest_per_question_with_stable_pk_ties(self):
        expected = {self.upload.pk: [], self.second_upload.pk: []}
        for index in range(12):
            response = self.create_response({})
            for question in (self.upload, self.second_upload):
                attachment = self.attach(response, question=question, name=f'Upload-{index:02}.png')
                expected[question.pk].append(attachment.pk)
        older = self.create_response({})
        self.attach(older, name='Older created last.png', at=self.submitted_at - timedelta(days=1))
        response = self.client.get(self.url)
        stats = self.page_stats(response)
        self.assertEqual(response.context['attachment_count'], 25)
        for question, total in ((self.upload, 13), (self.second_upload, 12)):
            with self.subTest(question=question.pk):
                self.assertEqual(stats[question.pk]['total'], total)
                self.assertEqual(
                    [attachment.pk for attachment in stats[question.pk]['attachments']],
                    list(reversed(expected[question.pk]))[:10],
                )
        self.assertEqual(self.normalized_stats(response), self.normalized_stats(self.client.get(self.results_url)))

    def test_foreign_survey_responses_and_mismatched_attachments_are_excluded(self):
        own = self.create_response({str(self.single.pk): 'Blue'})
        foreign = self.create_response({
            str(self.single.pk): 'FOREIGN_PRIVATE_CHOICE', str(self.text.pk): 'FOREIGN_PRIVATE_ANSWER',
        }, survey=self.other_survey)
        legitimate = self.attach(own, name='own.png')
        self.attach(foreign, name='FOREIGN_RESPONSE_OWN_QUESTION.png')
        self.attach(own, question=self.other_upload, name='OWN_RESPONSE_FOREIGN_QUESTION.png')
        self.attach(foreign, question=self.other_upload, name='FOREIGN_PRIVATE_FILE.png')
        response = self.client.get(self.url)
        stats = self.page_stats(response)
        self.assertEqual(response.context['total_responses'], 1)
        self.assertEqual(response.context['attachment_count'], 1)
        self.assertEqual([attachment.pk for attachment in stats[self.upload.pk]['attachments']], [legitimate.pk])
        self.assertEqual(stats[self.upload.pk]['total'], 1)
        self.assertEqual(stats[self.text.pk]['total'], 0)
        self.assertNotContains(response, 'FOREIGN_PRIVATE')
        self.assertNotContains(response, 'FOREIGN_RESPONSE_OWN_QUESTION')
        self.assertNotContains(response, 'OWN_RESPONSE_FOREIGN_QUESTION')
        self.assertNotIn(self.other_upload.pk, stats)

    def test_empty_survey_has_zero_counts_and_only_current_zero_choices(self):
        response = self.client.get(self.url)
        stats = self.page_stats(response)
        self.assertEqual(response.context['total_responses'], 0)
        self.assertEqual(response.context['responses_count'], 0)
        self.assertEqual(response.context['attachment_count'], 0)
        self.assertEqual(stats[self.text.pk]['answers'], [])
        self.assertEqual(stats[self.text.pk]['total'], 0)
        for question in (self.upload, self.second_upload):
            self.assertEqual(stats[question.pk]['attachments'], [])
            self.assertEqual(stats[question.pk]['total'], 0)
        self.assert_choices(stats[self.single.pk], [
            ('Blue', 0, 0.0, False), ('Green', 0, 0.0, False),
        ], total=0, answered=0, selected=0)
        self.assert_choices(stats[self.multiple.pk], [
            ('Web', 0, 0.0, False), ('Mobile', 0, 0.0, False),
        ], total=0, answered=0, selected=0)

    def test_owner_coowner_and_editor_receive_the_same_builder_statistics(self):
        self.create_response({str(self.text.pk): 'PRIVATE_AUTHORIZED_ANSWER', str(self.single.pk): 'Saved history'})
        expected = None
        for actor in (self.owner, self.coowner, self.editor):
            with self.subTest(actor=actor.username):
                self.client.force_login(actor)
                response = self.client.get(self.url)
                self.assertTemplateUsed(response, 'surveys/survey_management/survey_builder.html')
                self.assertTrue(response.context['builder_mode'])
                self.assertContains(response, 'PRIVATE_AUTHORIZED_ANSWER')
                current = self.normalized_stats(response)
                if expected is None:
                    expected = current
                self.assertEqual(current, expected)

    def test_viewer_outsider_and_public_detail_do_not_expose_builder_statistics(self):
        saved = self.create_response({
            str(self.text.pk): 'PRIVATE_STAT_ANSWER', str(self.single.pk): 'PRIVATE_STAT_HISTORY',
        })
        self.attach(saved, name='PRIVATE_STAT_FILE.png')
        for actor in (self.viewer, self.outsider, None):
            with self.subTest(actor=actor.username if actor else 'anonymous'):
                if actor:
                    self.client.force_login(actor)
                else:
                    self.client.logout()
                response = self.client.get(self.url)
                self.assertEqual(response.status_code, 200)
                self.assertTemplateUsed(response, 'surveys/survey_management/survey_detail.html')
                self.assertFalse(response.context['builder_mode'])
                self.assertIsNone(response.context.get('stats'))
                self.assertIsNone(response.context.get('attachment_count'))
                for private in ('PRIVATE_STAT_ANSWER', 'PRIVATE_STAT_HISTORY', 'PRIVATE_STAT_FILE'):
                    self.assertNotContains(response, private)

    def test_builder_get_does_not_rewrite_data_attachments_options_or_session_markers(self):
        Question.objects.filter(pk=self.single.pk).update(options=['Blue', 'Blue', {}, None])
        saved = self.create_response({str(self.single.pk): 'Historical', str(self.multiple.pk): ['Old', 'Old', {}]})
        self.attach(saved)
        session = self.client.session
        session[f'survey_done_{self.survey.pk}'] = True
        session[f'survey_response_{self.survey.pk}'] = saved.pk
        session[f'survey_access_{self.survey.pk}'] = 'existing-access-proof'
        session[ANONYMOUS_RECEIPTS_KEY] = [saved.pk]
        session.save()
        before_session = dict(self.client.session)
        before_questions = list(Question.objects.order_by('pk').values())
        before_responses = list(Response.objects.order_by('pk').values())
        before_attachments = list(ResponseAttachment.objects.order_by('pk').values())
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        mutations = [query['sql'] for query in queries if query['sql'].lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE'))]
        self.assertEqual(mutations, [])
        self.assertEqual(dict(self.client.session), before_session)
        self.assertEqual(list(Question.objects.order_by('pk').values()), before_questions)
        self.assertEqual(list(Response.objects.order_by('pk').values()), before_responses)
        self.assertEqual(list(ResponseAttachment.objects.order_by('pk').values()), before_attachments)

    def test_historical_labels_and_text_answers_are_escaped_in_builder_html(self):
        historical = '</script><script>alert("builder-history")</script><img src=x onerror=alert(1)>'
        text = '<img src=x onerror=alert("builder-text")>'
        self.create_response({str(self.single.pk): historical, str(self.text.pk): text})
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        stat = self.page_stats(response)[self.single.pk]
        self.assertEqual(stat['choices'][-1]['option'], historical)
        self.assertContains(response, escape(historical))
        self.assertContains(response, escape(text))
        self.assertNotContains(response, historical)
        self.assertNotContains(response, text)
