import csv
from datetime import datetime, timedelta, timezone as datetime_timezone
from html import unescape
from io import BytesIO, StringIO
import re
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from openpyxl import load_workbook

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from .models import Question, Response, ResponseAttachment, Survey, SurveyCollaborator


@override_settings(TIME_ZONE='UTC')
class SurveyResultsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.owner = users.create_user('results-owner')
        cls.editor = users.create_user('results-editor')
        cls.viewer = users.create_user('results-viewer')
        cls.outsider = users.create_user('results-outsider')
        cls.respondent = users.create_user('results-respondent', email='respondent@example.com')
        cls.survey = Survey.objects.create(title='Customer results', creator=cls.owner)
        cls.other_survey = Survey.objects.create(title='Private results', creator=cls.outsider)
        for user, role in ((cls.editor, 'editor'), (cls.viewer, 'viewer')):
            SurveyCollaborator.objects.create(survey=cls.survey, user=user, role=role)
        cls.text = Question.objects.create(
            survey=cls.survey, text='Feedback', question_type='text', order=1,
        )
        cls.single = Question.objects.create(
            survey=cls.survey, text='Colour', question_type='single', order=2,
            options=['Blue', 'Green'],
        )
        cls.multiple = Question.objects.create(
            survey=cls.survey, text='Platforms', question_type='multiple', order=3,
            options=['Web', 'Mobile', 'Desktop'],
        )
        cls.upload = Question.objects.create(
            survey=cls.survey, text='Screenshot', question_type='upload', order=4,
        )
        for index, kind in enumerate(('section', 'description', 'image', 'video'), 5):
            Question.objects.create(
                survey=cls.survey, text=f'Structural {kind}', question_type=kind, order=index,
            )

    def setUp(self):
        self.client.force_login(self.owner)
        self.enterContext(timezone.override('Asia/Ho_Chi_Minh'))
        storage = ResponseAttachment._meta.get_field('file').storage
        self.storage_url = patch.object(storage, 'url', side_effect=lambda name: f'/media/{name}')
        self.storage_url.start()
        self.addCleanup(self.storage_url.stop)
        self.url = reverse('surveys:survey_results', args=[self.survey.pk])

    def local_time(self, value):
        return datetime.fromisoformat(value).replace(tzinfo=timezone.get_current_timezone())

    def create_response(self, label='Answer', *, at='2026-12-02T12:00:00',
                        authenticated=True, data=None, survey=None):
        response = Response.objects.create(
            survey=survey or self.survey,
            respondent=self.respondent if authenticated else None,
            response_data=data if data is not None else {
                str(self.text.pk): label,
                str(self.single.pk): 'Blue',
                str(self.multiple.pk): ['Web', 'Desktop'],
            },
        )
        submitted_at = self.local_time(at) if isinstance(at, str) else at
        Response.objects.filter(pk=response.pk).update(submitted_at=submitted_at)
        response.submitted_at = submitted_at
        return response

    def attachment(self, response, name='screenshot.png', *, at=None):
        attachment = ResponseAttachment.objects.create(
            response=response, question=self.upload, file=f'results/{response.pk}/{name}',
            original_name=name, content_type='image/png',
        )
        if at is not None:
            ResponseAttachment.objects.filter(pk=attachment.pk).update(uploaded_at=at)
            attachment.uploaded_at = at
        return attachment

    def endpoint(self, name, survey=None):
        return reverse(f'surveys:{name}', args=[(survey or self.survey).pk])

    def csv_rows(self, response):
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.content.startswith(b'\xef\xbb\xbf'))
        self.assertEqual(response.content.count(b'\xef\xbb\xbf'), 1)
        return list(csv.reader(StringIO(response.content.decode('utf-8-sig'))))

    def excel_sheet(self, response):
        self.assertEqual(response.status_code, 200)
        return load_workbook(BytesIO(response.content)).active

    def page_ids(self, response):
        self.assertEqual(response.status_code, 200)
        return [item.pk for item in response.context['page_obj'].object_list]

    def stats_by_question(self, response):
        return {stat['question'].pk: stat for stat in response.context['stats']}

    def test_owner_editor_and_viewer_can_view_results_and_both_exports(self):
        self.create_response()
        for user in (self.owner, self.editor, self.viewer):
            self.client.force_login(user)
            for endpoint in ('survey_results', 'survey_export_csv', 'survey_export_excel'):
                with self.subTest(user=user.username, endpoint=endpoint):
                    response = self.client.get(self.endpoint(endpoint))
                    self.assertEqual(response.status_code, 200)

    def test_unrelated_other_survey_and_deleted_results_are_not_exposed(self):
        deleted = Survey.objects.create(title='Deleted results', creator=self.owner, is_deleted=True)
        self.create_response('PRIVATE RESPONSE MARKER')
        for user, survey in ((self.outsider, self.survey), (self.owner, self.other_survey),
                             (self.owner, deleted), (self.viewer, self.other_survey)):
            self.client.force_login(user)
            for endpoint in ('survey_results', 'survey_export_csv', 'survey_export_excel'):
                with self.subTest(user=user.username, survey=survey.pk, endpoint=endpoint):
                    response = self.client.get(self.endpoint(endpoint, survey))
                    self.assertEqual(response.status_code, 404)
                    self.assertNotIn(b'PRIVATE RESPONSE MARKER', response.content)
                    self.assertNotIn('Content-Disposition', response)

    def test_anonymous_users_are_redirected_to_login_for_all_endpoints(self):
        self.client.logout()
        for endpoint in ('survey_results', 'survey_export_csv', 'survey_export_excel'):
            with self.subTest(endpoint=endpoint):
                url = self.endpoint(endpoint)
                self.assertRedirects(
                    self.client.get(url), f"{reverse('surveys:login')}?next={url}",
                    fetch_redirect_response=False,
                )

    def test_date_filters_use_current_local_calendar_and_include_entire_end_day(self):
        before = self.create_response('Before', at='2026-12-01T23:59:59.999999')
        start = self.create_response('Start', at='2026-12-02T00:00:00')
        end = self.create_response('End', at='2026-12-02T23:59:59.999999')
        after = self.create_response('After', at='2026-12-03T00:00:00')
        # The first included response lies on the previous UTC day.
        self.assertEqual(start.submitted_at.astimezone(datetime_timezone.utc).day, 1)
        response = self.client.get(self.url, {'date_from': '2026-12-02', 'date_to': '2026-12-02'})
        self.assertEqual(self.page_ids(response), [end.pk, start.pk])
        self.assertEqual(response.context['total_responses'], 2)
        self.assertEqual(response.context['survey_total_responses'], 4)
        self.assertNotIn(before.pk, self.page_ids(response))
        self.assertNotIn(after.pk, self.page_ids(response))
        with self.subTest(timezone='America/New_York'), timezone.override('America/New_York'):
            self.create_response('Before DST day', at='2026-10-31T23:59:59.999999')
            midnight = self.create_response('DST midnight', at='2026-11-01T00:00:00')
            first_hour = self.create_response(
                'First repeated hour', at=self.local_time('2026-11-01T01:30:00').replace(fold=0),
            )
            second_hour = self.create_response(
                'Second repeated hour', at=self.local_time('2026-11-01T01:30:00').replace(fold=1),
            )
            late = self.create_response('DST late', at='2026-11-01T23:59:59.999999')
            next_day = self.create_response('After DST day', at='2026-11-02T00:00:00')
            self.assertEqual(
                next_day.submitted_at.astimezone(datetime_timezone.utc)
                - midnight.submitted_at.astimezone(datetime_timezone.utc),
                timedelta(hours=25),
            )
            response = self.client.get(self.url, {'date_from': '2026-11-01', 'date_to': '2026-11-01'})
            self.assertEqual(self.page_ids(response), [late.pk, second_hour.pk, first_hour.pk, midnight.pk])
            self.assertEqual(response.context['total_responses'], 4)

    def test_open_date_bounds_and_respondent_filters_combine(self):
        first = self.create_response('Early account', at='2026-12-01T12:00:00')
        middle = self.create_response('Guest', authenticated=False)
        last = self.create_response('Late account', at='2026-12-03T12:00:00')
        cases = (
            ({'date_from': '2026-12-02'}, [last.pk, middle.pk]),
            ({'date_to': '2026-12-02'}, [middle.pk, first.pk]),
            ({'respondent': 'authenticated'}, [last.pk, first.pk]),
            ({'respondent': 'anonymous'}, [middle.pk]),
            ({'date_from': '2026-12-02', 'date_to': '2026-12-03',
              'respondent': 'authenticated'}, [last.pk]),
            ({'respondent': 'all'}, [last.pk, middle.pk, first.pk]),
        )
        for query, expected in cases:
            with self.subTest(query=query):
                response = self.client.get(self.url, query)
                self.assertEqual(self.page_ids(response), expected)
                self.assertEqual(response.context['total_responses'], len(expected))
                self.assertEqual(response.context['survey_total_responses'], 3)
        deleted_user = get_user_model().objects.create_user('deleted-results-account')
        former_account = self.create_response('Deleted account response', at='2026-12-02T13:00:00')
        Response.objects.filter(pk=former_account.pk).update(respondent=deleted_user)
        deleted_user.delete()
        former_account.refresh_from_db()
        self.assertIsNone(former_account.respondent_id)
        response = self.client.get(self.url, {'respondent': 'anonymous'})
        self.assertEqual(self.page_ids(response), [former_account.pk, middle.pk])
        self.assertTrue(all(row['is_anonymous'] for row in response.context['response_rows']))
        response = self.client.get(self.url, {'respondent': 'authenticated'})
        self.assertEqual(self.page_ids(response), [last.pk, first.pk])

    def test_invalid_filters_return_400_without_unfiltered_results_or_exports(self):
        self.create_response('DO NOT EXPOSE UNFILTERED RESPONSE')
        cases = (
            {'date_from': 'not-a-date'}, {'date_to': '2026-02-30'},
            {'date_from': '2026-12-03', 'date_to': '2026-12-02'},
            {'respondent': 'staff'}, {'sort': '-respondent__password'},
        )
        for query in cases:
            for endpoint in ('survey_results', 'survey_export_csv', 'survey_export_excel'):
                with self.subTest(query=query, endpoint=endpoint):
                    response = self.client.get(self.endpoint(endpoint), query)
                    self.assertEqual(response.status_code, 400)
                    self.assertNotIn('Content-Disposition', response)
                    self.assertNotIn(b'DO NOT EXPOSE UNFILTERED RESPONSE', response.content)
                    if endpoint == 'survey_results':
                        self.assertTrue(response.context['filter_form'].errors)
                        self.assertFalse(list(response.context['responses']))
                        self.assertFalse(response.context['response_rows'])
                        self.assertEqual(response.context['total_responses'], 0)

    def test_empty_filtered_results_have_zero_stats_and_header_only_exports(self):
        self.create_response()
        query = {'date_from': '2027-01-01'}
        response = self.client.get(self.url, query)
        self.assertEqual(self.page_ids(response), [])
        self.assertEqual(response.context['total_responses'], 0)
        self.assertEqual(response.context['survey_total_responses'], 1)
        self.assertFalse(response.context['response_rows'])
        for stat in response.context['stats']:
            self.assertEqual(stat['total'], 0)
            for choice in stat.get('choices', []):
                self.assertEqual((choice['count'], choice['percentage']), (0, 0))
        rows = self.csv_rows(self.client.get(self.endpoint('survey_export_csv'), query))
        self.assertEqual(len(rows), 1)
        sheet = self.excel_sheet(self.client.get(self.endpoint('survey_export_excel'), query))
        self.assertEqual(sheet.max_row, 1)

    def test_default_newest_and_oldest_order_have_stable_primary_key_tiebreaker(self):
        first = self.create_response('First', at='2026-12-01T12:00:00')
        second = self.create_response('Second')
        third = self.create_response('Third')
        for query, expected in (({}, [third.pk, second.pk, first.pk]),
                                ({'sort': 'newest'}, [third.pk, second.pk, first.pk]),
                                ({'sort': 'oldest'}, [first.pk, second.pk, third.pk])):
            with self.subTest(query=query):
                self.assertEqual(self.page_ids(self.client.get(self.url, query)), expected)
                labels = {first.pk: 'First', second.pk: 'Second', third.pk: 'Third'}
                rows = self.csv_rows(self.client.get(self.endpoint('survey_export_csv'), query))
                sheet = self.excel_sheet(self.client.get(self.endpoint('survey_export_excel'), query))
                expected_labels = [labels[pk] for pk in expected]
                self.assertEqual([row[1] for row in rows[1:]], expected_labels)
                self.assertEqual([row[1] for row in list(sheet.values)[1:]], expected_labels)

    def test_pagination_keeps_filters_and_tied_responses_do_not_repeat_between_pages(self):
        included = [self.create_response(f'Included {index:02}') for index in range(15)]
        self.create_response('Guest excluded', authenticated=False)
        self.create_response('Date excluded', at='2026-12-01T12:00:00')
        query = {'date_from': '2026-12-02', 'date_to': '2026-12-02',
                 'respondent': 'authenticated', 'sort': 'oldest'}
        first_page = self.client.get(self.url, query)
        second_page = self.client.get(self.url, {**query, 'page': 2})
        self.assertEqual(self.page_ids(first_page), [item.pk for item in included[:12]])
        self.assertEqual(self.page_ids(second_page), [item.pk for item in included[12:]])
        self.assertEqual(second_page.context['total_responses'], 15)
        self.assertEqual(second_page.context['survey_total_responses'], 17)
        self.assertEqual([row['id'] for row in second_page.context['response_rows']],
                         [item.pk for item in included[12:]])
        self.assertEqual(parse_qs(second_page.context['pagination_query']), {
            key: [value] for key, value in query.items()
        })
        links = [urlsplit(unescape(value)) for value in re.findall(
            r'href="([^"]+)"', first_page.content.decode(),
        )]
        page_links = [parse_qs(link.query) for link in links
                      if link.path in ('', self.url) and parse_qs(link.query).get('page') == ['2']]
        self.assertTrue(page_links)
        for key, value in query.items():
            self.assertEqual(page_links[0][key], [value])

    def test_choice_stats_use_filtered_selections_as_percentage_denominator(self):
        qid = lambda question: str(question.pk)
        for data in (
            {qid(self.single): 'Blue', qid(self.multiple): ['Web', 'Mobile']},
            {qid(self.single): 'Green', qid(self.multiple): ['Web']},
            {qid(self.multiple): ['Desktop']}, {},
        ):
            self.create_response(data=data)
        self.create_response('Excluded', authenticated=False)
        response = self.client.get(self.url, {'respondent': 'authenticated'})
        stats = self.stats_by_question(response)
        single, multiple = stats[self.single.pk], stats[self.multiple.pk]
        self.assertEqual((single['total'], single['total_answered'], single['total_selected']), (4, 2, 2))
        self.assertEqual([(choice['count'], choice['percentage']) for choice in single['choices']],
                         [(1, 50.0), (1, 50.0)])
        self.assertEqual((multiple['total'], multiple['total_answered'], multiple['total_selected']), (4, 3, 4))
        self.assertEqual([(choice['count'], choice['percentage']) for choice in multiple['choices']],
                         [(2, 50.0), (1, 25.0), (1, 25.0)])

    def test_text_stats_cover_all_filtered_pages_and_sample_latest_ten_independent_of_sort(self):
        start = self.local_time('2026-12-02T00:00:00')
        for index in range(14):
            self.create_response(f'Feedback {index:02}', at=start + timedelta(minutes=index))
        for value in ('', '   ', None, ['legacy malformed answer']):
            self.create_response(data={str(self.text.pk): value})
        self.create_response('Guest excluded', authenticated=False)
        response = self.client.get(self.url, {'respondent': 'authenticated', 'sort': 'oldest', 'page': 2})
        stat = self.stats_by_question(response)[self.text.pk]
        self.assertEqual(stat['total'], 14)
        self.assertEqual(stat['answers'], [f'Feedback {index:02}' for index in range(13, 3, -1)])
        self.assertEqual(response.context['total_responses'], 18)

    def test_upload_stats_and_rows_only_include_filtered_response_attachments(self):
        start = self.local_time('2026-12-02T00:00:00')
        included = []
        for index in range(12):
            response = self.create_response(f'Upload {index:02}', at=start + timedelta(minutes=index))
            included.append(self.attachment(response, f'file-{index:02}.png', at=start + timedelta(minutes=index)))
        self.attachment(self.create_response('Guest', authenticated=False), 'guest-excluded.png')
        self.attachment(self.create_response('Other date', at='2026-12-01T12:00:00'), 'date-excluded.png')
        other_response = self.create_response('Other survey', survey=self.other_survey)
        self.attachment(other_response, 'survey-excluded.png')
        query = {'date_from': '2026-12-02', 'respondent': 'authenticated', 'sort': 'oldest'}
        response = self.client.get(self.url, query)
        stat = self.stats_by_question(response)[self.upload.pk]
        self.assertEqual(stat['total'], 12)
        self.assertEqual([item.pk for item in stat['attachments']], [item.pk for item in included[:1:-1]])
        rows = response.context['response_rows']
        self.assertEqual([row['answers'][-1]['attachment'].pk for row in rows], [item.pk for item in included])
        for endpoint in ('survey_export_csv', 'survey_export_excel'):
            exported = self.client.get(self.endpoint(endpoint), query)
            values = (self.csv_rows(exported) if endpoint.endswith('csv') else
                      list(self.excel_sheet(exported).values))
            joined = str(values)
            self.assertIn('file-00.png', joined)
            self.assertIn('file-11.png', joined)
            for excluded in ('guest-excluded.png', 'date-excluded.png', 'survey-excluded.png'):
                self.assertNotIn(excluded, joined)

    def test_question_counts_and_original_export_schema_exclude_structural_questions(self):
        saved = self.create_response('Feedback value')
        attachment = self.attachment(saved)
        response = self.client.get(self.url)
        self.assertEqual(response.context['question_count'], 4)
        self.assertEqual(len(response.context['stats']), 4)
        csv_response = self.client.get(self.endpoint('survey_export_csv'))
        rows = self.csv_rows(csv_response)
        self.assertEqual(rows[0], ['Thời gian', 'Feedback', 'Colour', 'Platforms', 'Screenshot'])
        self.assertEqual(rows[1], ['02/12/2026 12:00:00', 'Feedback value', 'Blue', 'Web | Desktop',
                                   f'http://testserver/media/{attachment.file.name}'])
        self.assertIn(f'khao_sat_{self.survey.pk}_ket_qua.csv', csv_response['Content-Disposition'])
        xlsx_response = self.client.get(self.endpoint('survey_export_excel'))
        sheet = self.excel_sheet(xlsx_response)
        self.assertEqual(sheet.title, f'Khảo sát {self.survey.pk}')
        self.assertEqual(list(sheet.values)[0], tuple(rows[0]))
        self.assertEqual(list(sheet.values)[1], (rows[1][0], 'Feedback value', 'Blue', 'Web, Desktop', rows[1][-1]))
        self.assertEqual(sheet.freeze_panes, 'A2')
        self.assertIn(f'khao_sat_{self.survey.pk}_ket_qua.xlsx', xlsx_response['Content-Disposition'])

    def test_exports_apply_combined_filters_and_sort_without_page_limit(self):
        start = self.local_time('2026-12-02T00:00:00')
        for index in range(15):
            self.create_response(f'Included {index:02}', at=start + timedelta(minutes=index))
        self.create_response('Wrong date', at='2026-12-03T00:00:00')
        self.create_response('Guest', authenticated=False)
        self.create_response('Wrong survey', survey=self.other_survey)
        for sort, indices in (('oldest', range(15)), ('newest', range(14, -1, -1))):
            with self.subTest(sort=sort):
                query = {'date_from': '2026-12-02', 'date_to': '2026-12-02',
                         'respondent': 'authenticated', 'sort': sort, 'page': 2}
                rows = self.csv_rows(self.client.get(self.endpoint('survey_export_csv'), query))
                sheet = self.excel_sheet(self.client.get(self.endpoint('survey_export_excel'), query))
                excel_rows = list(sheet.values)
                self.assertEqual(len(rows), 16)
                self.assertEqual(len(excel_rows), 16)
                self.assertEqual([row[1] for row in rows[1:]], [f'Included {i:02}' for i in indices])
                self.assertEqual([row[:3] for row in excel_rows], [tuple(row[:3]) for row in rows])

    def test_formula_like_text_and_headers_are_exported_as_literals(self):
        self.text.text = '=HYPERLINK("https://example.invalid")'
        self.text.save(update_fields=['text'])
        values = ('=1+1', '+SUM(1,2)', '-1+2', '@SUM(1,2)', ' \t=1+1', '\n+1', 'ordinary text')
        start = self.local_time('2026-12-02T00:00:00')
        for index, value in enumerate(values):
            self.create_response(data={str(self.text.pk): value}, at=start + timedelta(minutes=index))
        query = {'sort': 'oldest'}
        rows = self.csv_rows(self.client.get(self.endpoint('survey_export_csv'), query))
        self.assertEqual(rows[0][1], "'" + self.text.text)
        self.assertEqual([row[1] for row in rows[1:]], ["'" + value for value in values[:-1]] + [values[-1]])
        sheet = self.excel_sheet(self.client.get(self.endpoint('survey_export_excel'), query))
        self.assertEqual(sheet.cell(1, 2).value, self.text.text)
        self.assertEqual(sheet.cell(1, 2).data_type, 's')
        for row, value in enumerate(values, 2):
            self.assertEqual(sheet.cell(row, 2).value, value)
            self.assertEqual(sheet.cell(row, 2).data_type, 's')

    def test_response_rows_escape_text_identity_and_attachment_names(self):
        payload = '<script>alert("response")</script>'
        self.respondent.first_name = '<img src=x onerror=alert(1)>'
        self.respondent.save(update_fields=['first_name'])
        account = self.create_response(payload)
        self.attachment(account, '<svg onload=alert(1)>.png')
        guest = self.create_response('Guest response', authenticated=False)
        response = self.client.get(self.url)
        rows = {row['id']: row for row in response.context['response_rows']}
        self.assertTrue(rows[guest.pk]['is_anonymous'])
        self.assertFalse(rows[account.pk]['is_anonymous'])
        self.assertEqual(rows[account.pk]['answers'][0]['value'], payload)
        self.assertContains(response, '&lt;script&gt;alert(')
        self.assertContains(response, escape(self.respondent.first_name))
        self.assertContains(response, escape('<svg onload=alert(1)>.png'))
        self.assertNotContains(response, payload)
        self.assertNotContains(response, '<img src=x onerror=alert(1)>')
        self.assertNotContains(response, '<svg onload=alert(1)>.png')

    def test_query_count_does_not_grow_per_response_or_attachment_row(self):
        self.attachment(self.create_response('First'))
        with CaptureQueriesContext(connection) as small_queries:
            response = self.client.get(self.url)
            self.assertEqual(response.status_code, 200)
        for index in range(11):
            self.attachment(self.create_response(f'More {index}'))
        with CaptureQueriesContext(connection) as full_queries:
            response = self.client.get(self.url)
            self.assertEqual(response.status_code, 200)
        self.assertEqual(len(full_queries), len(small_queries))
        self.assertLessEqual(len(full_queries), 12)
