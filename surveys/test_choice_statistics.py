import csv
from datetime import datetime, timezone as datetime_timezone
from html.parser import HTMLParser
from io import BytesIO, StringIO
import json

from openpyxl import load_workbook

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from .models import Question, Response, Survey
from .response_results import build_statistics


class _ChartJSON(HTMLParser):
    def __init__(self):
        super().__init__()
        self.scripts = []
        self.current = None

    def handle_starttag(self, tag, attrs):
        if tag == 'script' and dict(attrs).get('type') == 'application/json':
            self.current = []

    def handle_data(self, data):
        if self.current is not None:
            self.current.append(data)

    def handle_endtag(self, tag):
        if tag == 'script' and self.current is not None:
            self.scripts.append(''.join(self.current))
            self.current = None


@override_settings(TIME_ZONE='UTC')
class ChoiceStatisticsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.owner = users.create_user('choice-stat-owner')
        cls.respondent = users.create_user('choice-stat-respondent')
        cls.survey = Survey.objects.create(creator=cls.owner, title='Historical choices')
        cls.other_survey = Survey.objects.create(creator=cls.owner, title='Other choices')
        cls.single = Question.objects.create(
            survey=cls.survey, text='Single selection', question_type='single',
            order=1, options=['Blue', 'Green'],
        )
        cls.multiple = Question.objects.create(
            survey=cls.survey, text='Multiple selections', question_type='multiple',
            order=2, options=['Web', 'Mobile'],
        )

    def setUp(self):
        self.client.force_login(self.owner)
        self.enterContext(timezone.override('UTC'))
        self.url = reverse('surveys:survey_results', args=[self.survey.pk])

    def create_response(self, data, *, authenticated=True, day=2, survey=None):
        response = Response.objects.create(
            survey=survey or self.survey, respondent=self.respondent if authenticated else None,
            response_data=data,
        )
        submitted_at = datetime(2026, 12, day, 12, tzinfo=datetime_timezone.utc)
        Response.objects.filter(pk=response.pk).update(submitted_at=submitted_at)
        response.submitted_at = submitted_at
        return response

    def answers(self, single='Blue', multiple=None):
        return {
            str(self.single.pk): single,
            str(self.multiple.pk): multiple if multiple is not None else ['Web'],
        }

    def statistics(self, *, responses=None):
        responses = self.survey.responses.all() if responses is None else responses
        questions = list(self.survey.questions.order_by('order', 'pk'))
        return {stat['question'].pk: stat for stat in build_statistics(questions, responses, responses.count())}

    def page_stats(self, page):
        self.assertEqual(page.status_code, 200)
        return {stat['question'].pk: stat for stat in page.context['stats']}

    def assert_choices(self, stat, expected, *, total, answered, selected):
        """Expected rows are (raw option, count, percentage, historical)."""
        self.assertEqual((stat['total'], stat['total_answered'], stat['total_selected']),
                         (total, answered, selected))
        self.assertEqual(stat['has_historical_choices'], any(row[3] for row in expected))
        self.assertEqual(stat['choices'], [{
            'option': option,
            'label': option or '(Lựa chọn trống)',
            'index': index,
            'is_historical': historical,
            'count': count,
            'percentage': percentage,
        } for index, (option, count, percentage, historical) in enumerate(expected)])
        self.assertEqual(sum(choice['count'] for choice in stat['choices']), selected)

    def export(self, endpoint, query=None):
        result = self.client.get(reverse(f'surveys:{endpoint}', args=[self.survey.pk]), query or {})
        self.assertEqual(result.status_code, 200)
        return result

    def test_historical_single_answers_count_in_denominator_with_current_zero_choices(self):
        for value in ('Blue', 'Removed choice', 'Removed choice'):
            self.create_response({str(self.single.pk): value})
        self.create_response({})
        stat = self.statistics()[self.single.pk]
        self.assert_choices(stat, [
            ('Blue', 1, 33.3, False), ('Green', 0, 0.0, False),
            ('Removed choice', 2, 66.7, True),
        ], total=4, answered=3, selected=3)

    def test_historical_multiple_answers_count_once_per_response_and_keep_all_labels(self):
        for values in (['Web', 'Removed', 'Removed'], ['Removed', 'Old', 'Old'], ['Web', 'Web'], []):
            self.create_response({str(self.multiple.pk): values})
        stat = self.statistics()[self.multiple.pk]
        self.assert_choices(stat, [
            ('Web', 2, 40.0, False), ('Mobile', 0, 0.0, False),
            ('Old', 1, 20.0, True), ('Removed', 2, 40.0, True),
        ], total=4, answered=3, selected=5)

    def test_duplicate_current_labels_merge_without_inflating_denominator(self):
        Question.objects.filter(pk=self.single.pk).update(options=['Blue', 'Blue', 'Green', 'Blue'])
        Question.objects.filter(pk=self.multiple.pk).update(options=['Web', 'Web', 'Mobile', 'Web'])
        self.create_response(self.answers('Blue', ['Web', 'Web', 'Mobile']))
        self.create_response(self.answers('Green', ['Web']))
        stats = self.statistics()
        self.assert_choices(stats[self.single.pk], [
            ('Blue', 1, 50.0, False), ('Green', 1, 50.0, False),
        ], total=2, answered=2, selected=2)
        self.assert_choices(stats[self.multiple.pk], [
            ('Web', 2, 66.7, False), ('Mobile', 1, 33.3, False),
        ], total=2, answered=2, selected=3)

    def test_renaming_and_deleting_all_current_options_keeps_saved_answers(self):
        self.create_response(self.answers('Blue', ['Web', 'Mobile']))
        Question.objects.filter(pk=self.single.pk).update(options=['Renamed Blue'])
        Question.objects.filter(pk=self.multiple.pk).update(options=[])
        stats = self.statistics()
        self.assert_choices(stats[self.single.pk], [
            ('Renamed Blue', 0, 0.0, False), ('Blue', 1, 100.0, True),
        ], total=1, answered=1, selected=1)
        self.assert_choices(stats[self.multiple.pk], [
            ('Mobile', 1, 50.0, True), ('Web', 1, 50.0, True),
        ], total=1, answered=1, selected=2)

    def test_valid_empty_and_whitespace_labels_are_not_discarded(self):
        Question.objects.filter(pk=self.single.pk).update(options=[''])
        Question.objects.filter(pk=self.multiple.pk).update(options=[''])
        for value in ('', ' ', '\t'):
            self.create_response({str(self.single.pk): value})
        self.create_response({str(self.multiple.pk): ['', '', ' ', '\t', '\t']})
        stats = self.statistics()
        expected = [('', 1, 33.3, False), ('\t', 1, 33.3, True), (' ', 1, 33.3, True)]
        self.assert_choices(stats[self.single.pk], expected, total=4, answered=3, selected=3)
        self.assert_choices(stats[self.multiple.pk], expected, total=4, answered=1, selected=3)

    def test_non_list_option_containers_are_ignored_instead_of_becoming_choices(self):
        self.create_response(self.answers('Saved single', ['Saved multiple']))
        for malformed in (None, 'Saved single', {'Saved single': True}, 123, True):
            with self.subTest(options=malformed):
                self.survey.questions.update(options=malformed)
                stats = self.statistics()
                self.assert_choices(stats[self.single.pk], [('Saved single', 1, 100.0, True)],
                                    total=1, answered=1, selected=1)
                self.assert_choices(stats[self.multiple.pk], [('Saved multiple', 1, 100.0, True)],
                                    total=1, answered=1, selected=1)

    def test_mixed_current_option_list_keeps_only_first_occurrence_of_each_string(self):
        options = ['Zed', None, 'Alpha', 1, True, ['nested'], {'value': 'bad'}, '', 'Zed', 'alpha']
        self.survey.questions.update(options=options)
        self.create_response(self.answers('Alpha', ['Zed', 'alpha']))
        stats = self.statistics()
        self.assert_choices(stats[self.single.pk], [
            ('Zed', 0, 0.0, False), ('Alpha', 1, 100.0, False),
            ('', 0, 0.0, False), ('alpha', 0, 0.0, False),
        ], total=1, answered=1, selected=1)
        self.assert_choices(stats[self.multiple.pk], [
            ('Zed', 1, 50.0, False), ('Alpha', 0, 0.0, False),
            ('', 0, 0.0, False), ('alpha', 1, 50.0, False),
        ], total=1, answered=1, selected=2)

    def test_wrong_saved_answer_types_do_not_create_selections_or_historical_labels(self):
        invalid = (None, True, False, 0, 3.5, {}, {'nested': 'Blue'})
        for value in invalid:
            self.create_response({str(self.single.pk): value, str(self.multiple.pk): value})
        self.create_response(self.answers(['Blue'], 'Web'))
        stats = self.statistics()
        self.assert_choices(stats[self.single.pk], [('Blue', 0, 0, False), ('Green', 0, 0, False)],
                            total=8, answered=0, selected=0)
        self.assert_choices(stats[self.multiple.pk], [('Web', 0, 0, False), ('Mobile', 0, 0, False)],
                            total=8, answered=0, selected=0)

    def test_malformed_top_level_response_data_is_ignored_without_reducing_response_total(self):
        for data in ([], ['Blue'], 'Blue', 12, True, False):
            self.create_response(data)
        self.create_response(self.answers('Removed', ['Past']))
        stats = self.statistics()
        self.assert_choices(stats[self.single.pk], [
            ('Blue', 0, 0, False), ('Green', 0, 0, False), ('Removed', 1, 100.0, True),
        ], total=7, answered=1, selected=1)
        self.assert_choices(stats[self.multiple.pk], [
            ('Web', 0, 0, False), ('Mobile', 0, 0, False), ('Past', 1, 100.0, True),
        ], total=7, answered=1, selected=1)

    def test_multiple_saved_list_filters_non_strings_before_deduplicating(self):
        self.create_response({str(self.multiple.pk): ['Web', None, {}, [], 1, False, 'Old', 'Old', '']})
        stat = self.statistics()[self.multiple.pk]
        self.assert_choices(stat, [
            ('Web', 1, 33.3, False), ('Mobile', 0, 0, False),
            ('', 1, 33.3, True), ('Old', 1, 33.3, True),
        ], total=1, answered=1, selected=3)

    def test_choice_order_is_current_order_then_casefolded_historical_order_for_both_sorts(self):
        self.survey.questions.update(options=['z', 'Zulu', 'z'])
        labels = ['z', 'alpha', 'Alpha', 'ä', 'Beta', 'beta', 'a']
        for label in labels:
            self.create_response(self.answers(label, [label]))
        expected_order = ['z', 'Zulu', 'a', 'Alpha', 'alpha', 'Beta', 'beta', 'ä']
        choices_by_sort = []
        for sort in ('newest', 'oldest'):
            page = self.client.get(self.url, {'sort': sort})
            stats = self.page_stats(page)
            choices_by_sort.append([stats[self.single.pk]['choices'], stats[self.multiple.pk]['choices']])
            for stat in stats.values():
                self.assertEqual([choice['option'] for choice in stat['choices']], expected_order)
                self.assertEqual([choice['index'] for choice in stat['choices']], list(range(len(expected_order))))
                self.assertEqual([choice['is_historical'] for choice in stat['choices']], [False, False] + [True] * 6)
        self.assertEqual(choices_by_sort[0], choices_by_sort[1])

    def test_historical_labels_are_observed_only_within_the_combined_filtered_survey_rows(self):
        self.create_response(self.answers('Included single', ['Included multiple']))
        self.create_response(self.answers('Excluded guest', ['Excluded guest']), authenticated=False)
        self.create_response(self.answers('Excluded day', ['Excluded day']), day=1)
        self.create_response(self.answers('Excluded survey', ['Excluded survey']), survey=self.other_survey)
        page = self.client.get(self.url, {
            'date_from': '2026-12-02', 'date_to': '2026-12-02', 'respondent': 'authenticated',
        })
        stats = self.page_stats(page)
        self.assertEqual(page.context['total_responses'], 1)
        self.assertEqual(page.context['survey_total_responses'], 3)
        self.assert_choices(stats[self.single.pk], [
            ('Blue', 0, 0, False), ('Green', 0, 0, False), ('Included single', 1, 100.0, True),
        ], total=1, answered=1, selected=1)
        self.assert_choices(stats[self.multiple.pk], [
            ('Web', 0, 0, False), ('Mobile', 0, 0, False), ('Included multiple', 1, 100.0, True),
        ], total=1, answered=1, selected=1)
        for excluded in ('Excluded guest', 'Excluded day', 'Excluded survey'):
            self.assertNotContains(page, excluded)

    def test_empty_filtered_set_has_only_current_zero_choices_and_no_historical_flag(self):
        self.create_response(self.answers('Removed', ['Past']))
        page = self.client.get(self.url, {'respondent': 'anonymous'})
        stats = self.page_stats(page)
        self.assert_choices(stats[self.single.pk], [('Blue', 0, 0, False), ('Green', 0, 0, False)],
                            total=0, answered=0, selected=0)
        self.assert_choices(stats[self.multiple.pk], [('Web', 0, 0, False), ('Mobile', 0, 0, False)],
                            total=0, answered=0, selected=0)
        self.assertNotContains(page, 'Removed')
        self.assertNotContains(page, 'Past')

    def test_statistics_cover_every_filtered_page_and_exports_are_unpaginated(self):
        for index in range(15):
            self.create_response(self.answers(
                'Older history' if index == 0 else 'Blue',
                ['Web', 'Late history' if index == 14 else 'Mobile'],
            ))
        self.create_response(self.answers('Excluded', ['Excluded']), authenticated=False)
        query = {'respondent': 'authenticated', 'sort': 'oldest'}
        pages = [self.client.get(self.url, {**query, 'page': page}) for page in (1, 2)]
        self.assertEqual([len(page.context['response_rows']) for page in pages], [12, 3])
        for page in pages:
            stats = self.page_stats(page)
            self.assertEqual(page.context['total_responses'], 15)
            self.assert_choices(stats[self.single.pk], [
                ('Blue', 14, 93.3, False), ('Green', 0, 0, False), ('Older history', 1, 6.7, True),
            ], total=15, answered=15, selected=15)
            self.assert_choices(stats[self.multiple.pk], [
                ('Web', 15, 50.0, False), ('Mobile', 14, 46.7, False), ('Late history', 1, 3.3, True),
            ], total=15, answered=15, selected=30)
        exported = self.export('survey_export_csv', {**query, 'page': 2})
        rows = list(csv.reader(StringIO(exported.content.decode('utf-8-sig'))))
        self.assertEqual(len(rows), 16)
        self.assertEqual(rows[1][1], 'Older history')
        self.assertEqual(rows[-1][2], 'Web | Late history')

    def test_statistics_and_results_get_do_not_rewrite_current_options_or_stored_answers(self):
        self.survey.questions.update(options=['Current', 'Current', {}, None])
        self.create_response(self.answers('Historical', ['Historical', 'Historical', {}]))
        before_questions = list(self.survey.questions.order_by('pk').values_list('pk', 'options'))
        before_answers = list(self.survey.responses.values_list('pk', 'response_data'))
        questions = list(self.survey.questions.order_by('order', 'pk'))
        with CaptureQueriesContext(connection) as queries:
            build_statistics(questions, self.survey.responses.all(), 1)
            page = self.client.get(self.url)
        self.assertEqual(page.status_code, 200)
        mutations = [query['sql'] for query in queries if query['sql'].lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE'))]
        self.assertEqual(mutations, [])
        self.assertEqual([(question.pk, question.options) for question in questions], before_questions)
        self.assertEqual(list(self.survey.questions.order_by('pk').values_list('pk', 'options')), before_questions)
        self.assertEqual(list(self.survey.responses.values_list('pk', 'response_data')), before_answers)

    def test_historical_choices_escape_html_and_chart_json_round_trips_raw_labels(self):
        payload = '</script><script>alert("historical")</script><img src=x onerror=alert(1)>'
        self.create_response(self.answers(payload, [payload, '<b>Old label</b>']))
        page = self.client.get(self.url)
        stats = self.page_stats(page)
        self.assertTrue(stats[self.single.pk]['has_historical_choices'])
        self.assertContains(page, escape(payload))
        self.assertContains(page, escape('<b>Old label</b>'))
        self.assertNotContains(page, payload)
        self.assertNotContains(page, '<b>Old label</b>')
        parser = _ChartJSON()
        parser.feed(page.content.decode())
        self.assertEqual(len(parser.scripts), 2)
        parsed = [json.loads(script) for script in parser.scripts]
        self.assertEqual(parsed, [stats[self.single.pk]['choices'], stats[self.multiple.pk]['choices']])
        for script in parser.scripts:
            self.assertNotIn('<', script)
            self.assertNotIn('>', script)

    def test_safe_exports_preserve_historical_values_and_duplicate_saved_selections(self):
        single = '=SUM(1,2)'
        multiple = ['=1+1', 'Old label', 'Old label']
        self.create_response(self.answers(single, multiple))
        self.create_response(self.answers('Excluded', ['Excluded']), authenticated=False)
        query = {'respondent': 'authenticated', 'sort': 'oldest'}
        stats = self.page_stats(self.client.get(self.url, query))
        self.assert_choices(stats[self.single.pk], [
            ('Blue', 0, 0, False), ('Green', 0, 0, False), (single, 1, 100.0, True),
        ], total=1, answered=1, selected=1)
        self.assert_choices(stats[self.multiple.pk], [
            ('Web', 0, 0, False), ('Mobile', 0, 0, False),
            ('=1+1', 1, 50.0, True), ('Old label', 1, 50.0, True),
        ], total=1, answered=1, selected=2)
        csv_result = self.export('survey_export_csv', query)
        self.assertTrue(csv_result.content.startswith(b'\xef\xbb\xbf'))
        self.assertEqual(csv_result.content.count(b'\xef\xbb\xbf'), 1)
        csv_rows = list(csv.reader(StringIO(csv_result.content.decode('utf-8-sig'))))
        self.assertEqual(csv_rows[0], ['Thời gian', self.single.text, self.multiple.text])
        self.assertEqual(csv_rows[1][1:], ["'" + single, "'" + ' | '.join(multiple)])
        self.assertEqual(len(csv_rows), 2)
        sheet = load_workbook(BytesIO(self.export('survey_export_excel', query).content)).active
        self.assertEqual(sheet.cell(2, 2).value, single)
        self.assertEqual(sheet.cell(2, 3).value, ', '.join(multiple))
        self.assertEqual((sheet.cell(2, 2).data_type, sheet.cell(2, 3).data_type), ('s', 's'))

    def test_no_responses_or_options_produce_no_selections_and_no_fake_history(self):
        self.survey.questions.update(options=[])
        stats = self.statistics()
        for stat in stats.values():
            self.assert_choices(stat, [], total=0, answered=0, selected=0)
