import json
from io import BytesIO
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

from PIL import Image

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError
from django.test import Client, TestCase
from django.urls import reverse

from .models import Question, QuestionCreationReceipt, Survey, SurveyCollaborator


class SurveyBuilderApiTests(TestCase):
    JSON_ENDPOINTS = (
        'question_add_ajax', 'question_update_ajax', 'question_reorder_ajax',
        'survey_publish_toggle_ajax', 'choice_add_ajax', 'choice_delete_ajax',
    )
    ALL_ENDPOINTS = (*JSON_ENDPOINTS, 'question_delete_ajax', 'question_image_upload_ajax')

    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.owner = users.create_user('builder-owner')
        cls.coowner = users.create_user('builder-coowner')
        cls.editor = users.create_user('builder-editor')
        cls.viewer = users.create_user('builder-viewer')
        cls.outsider = users.create_user('builder-outsider')
        cls.survey = Survey.objects.create(title='Builder test', creator=cls.owner, is_active=False)
        cls.other_survey = Survey.objects.create(title='Another survey', creator=cls.outsider)
        for user, role in ((cls.coowner, 'owner'), (cls.editor, 'editor'), (cls.viewer, 'viewer')):
            SurveyCollaborator.objects.create(survey=cls.survey, user=user, role=role)
        cls.question = Question.objects.create(
            survey=cls.survey, text='Original question', question_type='single', order=2,
            options=['First', 'Second'], subtitle='Original subtitle', media_url='/media/original.png',
        )
        cls.text_question = Question.objects.create(
            survey=cls.survey, text='Text answer', question_type='text', order=5,
        )
        cls.image_question = Question.objects.create(
            survey=cls.survey, text='Image heading', question_type='image', order=8,
        )
        cls.foreign_question = Question.objects.create(
            survey=cls.other_survey, text='Private question', question_type='single',
            options=['Private'], order=9,
        )

    def setUp(self):
        self.client.force_login(self.owner)
        self.storage = Mock()
        self.storage.save.return_value = 'mock.png'
        self.storage.url.return_value = '/media/question_images/mock.png'
        storage_class = patch('surveys.views.api.FileSystemStorage', return_value=self.storage)
        storage_class.start()
        self.addCleanup(storage_class.stop)

    def url(self, endpoint, *, survey=None, question=None):
        target = survey or self.survey if endpoint in {
            'question_add_ajax', 'question_reorder_ajax', 'survey_publish_toggle_ajax',
        } else question or self.question
        return reverse(f'surveys:{endpoint}', args=[target.pk])

    def image_upload(self):
        stream = BytesIO()
        with Image.new('RGB', (2, 2), 'blue') as image:
            image.save(stream, format='PNG')
        return SimpleUploadedFile('mock.png', stream.getvalue(), content_type='image/png')

    def post(self, endpoint, payload=None, *, survey=None, question=None):
        return self.client.post(
            self.url(endpoint, survey=survey, question=question),
            json.dumps({} if payload is None else payload), content_type='application/json',
        )

    def payload(self, endpoint):
        return {
            'question_add_ajax': {'text': 'New question', 'question_type': 'single'},
            'question_update_ajax': {'text': 'Updated question'},
            'question_reorder_ajax': {'orders': self.orders()},
            'survey_publish_toggle_ajax': {'is_active': True},
            'choice_add_ajax': {'text': 'Third'},
            'choice_delete_ajax': {'index': 0},
        }.get(endpoint, {})

    def orders(self):
        return [{'id': pk, 'order': index} for index, pk in enumerate(
            self.survey.questions.order_by('-pk').values_list('pk', flat=True), 1,
        )]

    def snapshot(self):
        return {
            'questions': list(Question.objects.order_by('pk').values()),
            'surveys': list(Survey.objects.order_by('pk').values()),
        }

    def assert_success(self, response):
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIs(response.json()['success'], True)

    def assert_invalid(self, response, before, *, status=400):
        self.assertEqual(response.status_code, status, response.content)
        data = response.json()
        self.assertIs(data['success'], False)
        self.assertTrue(data.get('error'))
        self.assertEqual(self.snapshot(), before)

    def test_creator_coowner_and_editor_can_mutate_questions_choices_and_order(self):
        for user in (self.owner, self.coowner, self.editor):
            with self.subTest(role=user.username):
                self.client.force_login(user)
                response = self.post('question_add_ajax', {
                    'text': 'New choice question', 'question_type': 'single', 'choices': ['One'],
                })
                self.assert_success(response)
                created = Question.objects.get(pk=response.json()['question']['id'])
                self.assert_success(self.post('question_update_ajax', {'text': 'Edited'}, question=created))
                self.assert_success(self.post('question_reorder_ajax', {'orders': self.orders()}))
                self.assert_success(self.post('choice_add_ajax', {'text': 'Two'}, question=created))
                self.assert_success(self.post('choice_delete_ajax', {'index': 0}, question=created))
                created.refresh_from_db()
                self.assertEqual((created.text, created.options), ('Edited', ['Two']))
                self.assert_success(self.client.post(self.url('question_delete_ajax', question=created)))
                self.assertFalse(Question.objects.filter(pk=created.pk).exists())
                upload = self.client.post(self.url('question_image_upload_ajax', question=self.image_question), {
                    'image': self.image_upload(),
                })
                self.assert_success(upload)
                self.image_question.refresh_from_db()
                self.assertEqual(self.image_question.media_url, '/media/question_images/mock.png')

    def test_viewer_and_outsider_cannot_mutate_any_builder_endpoint(self):
        before = self.snapshot()
        for user in (self.viewer, self.outsider):
            self.client.force_login(user)
            for endpoint in self.ALL_ENDPOINTS:
                with self.subTest(user=user.username, endpoint=endpoint):
                    response = self.post(endpoint, self.payload(endpoint))
                    self.assertEqual(response.status_code, 403)
                    self.assertIs(response.json()['success'], False)
                    self.assertEqual(self.snapshot(), before)
        self.storage.save.assert_not_called()

    def test_anonymous_builder_requests_redirect_to_real_login(self):
        self.client.logout()
        before = self.snapshot()
        for endpoint in self.ALL_ENDPOINTS:
            with self.subTest(endpoint=endpoint):
                url = self.url(endpoint)
                self.assertRedirects(
                    self.post(endpoint, self.payload(endpoint)),
                    f"{reverse('surveys:login')}?next={url}", fetch_redirect_response=False,
                )
        self.assertEqual(self.snapshot(), before)
        self.storage.save.assert_not_called()

    def test_all_builder_endpoints_reject_get(self):
        before = self.snapshot()
        for endpoint in self.ALL_ENDPOINTS:
            with self.subTest(endpoint=endpoint):
                response = self.client.get(self.url(endpoint))
                self.assertEqual(response.status_code, 405)
                self.assertEqual(response['Allow'], 'POST')
        self.assertEqual(self.snapshot(), before)

    def test_deleted_survey_hides_every_builder_endpoint_including_image_upload(self):
        self.survey.is_deleted = True
        self.survey.save(update_fields=['is_deleted'])
        before = self.snapshot()
        for endpoint in self.ALL_ENDPOINTS:
            with self.subTest(endpoint=endpoint):
                response = self.post(endpoint, self.payload(endpoint))
                self.assertEqual(response.status_code, 404)
                self.assertEqual(self.snapshot(), before)
        self.storage.save.assert_not_called()

    def test_malformed_empty_and_nonobject_json_reject_without_mutation(self):
        before = self.snapshot()
        bodies = ('', '{broken', '[]', '[{"text":"x"}]', 'null', 'true', '42', '"text"',
                  '{"order": NaN}', '{"order": Infinity}')
        for endpoint in self.JSON_ENDPOINTS:
            for body in bodies:
                with self.subTest(endpoint=endpoint, body=body):
                    response = self.client.post(self.url(endpoint), body, content_type='application/json')
                    self.assert_invalid(response, before)

    def test_add_trims_text_and_choice_labels_and_preserves_index_zero(self):
        response = self.post('question_add_ajax', {
            'text': '  Choose a colour  ', 'question_type': 'single', 'choices': ['  Blue  ', ' Green '],
            'is_required': False, 'order': 0, 'subtitle': 'Explanation', 'media_url': '/media/example.png',
        })
        self.assert_success(response)
        question = Question.objects.get(pk=response.json()['question']['id'])
        self.assertEqual((question.text, question.options, question.order, question.is_required),
                         ('Choose a colour', ['Blue', 'Green'], 0, False))
        response = self.post('choice_delete_ajax', {'index': 0}, question=question)
        self.assert_success(response)
        self.assertEqual(response.json()['removed_option'], 'Blue')
        question.refresh_from_db()
        self.assertEqual(question.options, ['Green'])

    def test_add_accepts_all_declared_question_types(self):
        for kind, _ in Question.QUESTION_TYPES:
            with self.subTest(question_type=kind):
                response = self.post('question_add_ajax', {
                    'text': f'Valid {kind}', 'question_type': kind,
                })
                self.assert_success(response)
                question = Question.objects.get(pk=response.json()['question']['id'])
                self.assertEqual(question.question_type, kind)

    def invalid_fields(self):
        return (
            {'text': ''}, {'text': ' \n\t '}, {'text': None}, {'text': 12},
            {'question_type': 'unknown'}, {'question_type': None},
            {'order': True}, {'order': False}, {'order': '2'}, {'order': 1.5},
            {'order': -1}, {'order': 2147483648}, {'order': -2147483649},
            {'is_required': 'false'}, {'is_required': 1}, {'is_required': None},
            {'choices': 'Blue'}, {'choices': None}, {'choices': [1]},
            {'choices': ['Blue', ' ']}, {'choices': ['Blue', None]}, {'choices': [True]},
            {'options': ['']}, {'options': {}}, {'options': ['Blue', {'text': 'Green'}]},
            {'subtitle': []}, {'subtitle': 1}, {'subtitle': None},
            {'media_url': {}}, {'media_url': False}, {'media_url': None},
        )

    def test_invalid_add_fields_create_no_partial_question(self):
        before = self.snapshot()
        for invalid in self.invalid_fields():
            with self.subTest(invalid=invalid):
                response = self.post('question_add_ajax', {'text': 'Valid initial text', **invalid})
                self.assert_invalid(response, before)
        self.assert_invalid(self.post('question_add_ajax', {}), before)

    def test_invalid_update_fields_do_not_save_other_valid_changes(self):
        before = self.snapshot()
        for invalid in self.invalid_fields():
            with self.subTest(invalid=invalid):
                payload = {'text': 'Should not be saved', 'subtitle': 'Should stay unchanged', **invalid}
                self.assert_invalid(self.post('question_update_ajax', payload), before)

    def test_choices_and_options_together_are_rejected_even_when_choices_empty(self):
        before = self.snapshot()
        for endpoint in ('question_add_ajax', 'question_update_ajax'):
            for choices, options in (([], ['Fallback']), (['Choice'], ['Option']), ([], [])):
                with self.subTest(endpoint=endpoint, choices=choices, options=options):
                    self.assert_invalid(self.post(endpoint, {
                        'text': 'Should not persist', 'choices': choices, 'options': options,
                    }), before)

    def test_explicit_empty_choices_clear_existing_options_and_omitted_fields_stay(self):
        for alias in ('choices', 'options'):
            with self.subTest(alias=alias):
                Question.objects.filter(pk=self.question.pk).update(options=['First', 'Second'])
                self.assert_success(self.post('question_update_ajax', {alias: []}))
                self.question.refresh_from_db()
                self.assertEqual(self.question.options, [])
                self.assertEqual(self.question.text, 'Original question')
                self.assertEqual(self.question.subtitle, 'Original subtitle')
                self.assertEqual(self.question.media_url, '/media/original.png')
                self.assert_success(self.post('question_update_ajax', {'text': 'Original question'}))
                self.question.refresh_from_db()
                self.assertEqual(self.question.options, [])
        before = self.snapshot()
        self.assert_success(self.post('question_update_ajax', {}))
        self.assertEqual(self.snapshot(), before)

    def test_add_without_order_uses_maximum_order_plus_one_after_gaps(self):
        response = self.post('question_add_ajax', {'text': 'Appended question'})
        self.assert_success(response)
        self.assertEqual(response.json()['question']['order'], 9)
        self.assertEqual(Question.objects.get(pk=response.json()['question']['id']).order, 9)

    def test_implicit_order_overflow_returns_400_without_creating_question(self):
        Question.objects.filter(pk=self.image_question.pk).update(order=2147483647)
        before = self.snapshot()
        self.assert_invalid(self.post('question_add_ajax', {'text': 'Overflow question'}), before)

    def test_full_reorder_accepts_exact_question_set_with_contiguous_orders(self):
        orders = self.orders()
        self.assert_success(self.post('question_reorder_ajax', {'orders': orders}))
        expected = [(item['id'], item['order']) for item in orders]
        self.assertEqual(list(self.survey.questions.order_by('order').values_list('pk', 'order')), expected)
        self.foreign_question.refresh_from_db()
        self.assertEqual(self.foreign_question.order, 9)

    def test_reorder_requires_exact_unique_survey_question_set_atomically(self):
        valid = self.orders()
        invalid_orders = (
            valid[:-1],
            [valid[0], valid[0], valid[-1]],
            [*valid[:-1], {'id': self.foreign_question.pk, 'order': len(valid)}],
            [*valid[:-1], {'id': 999999, 'order': len(valid)}],
            [*valid, {'id': self.foreign_question.pk, 'order': len(valid) + 1}],
            [],
        )
        before = self.snapshot()
        for orders in invalid_orders:
            with self.subTest(orders=orders):
                self.assert_invalid(self.post('question_reorder_ajax', {'orders': orders}), before)

    def test_reorder_rejects_invalid_item_types_and_noncontiguous_orders_atomically(self):
        valid = self.orders()
        invalid_orders = (
            [valid[0], None, valid[-1]], [valid[0], [], valid[-1]],
            [valid[0], {'order': 2}, valid[-1]], [valid[0], {'id': self.question.pk}, valid[-1]],
            [{**valid[0], 'id': True}, *valid[1:]],
            [{**valid[0], 'id': str(valid[0]['id'])}, *valid[1:]],
            [{**valid[0], 'order': True}, *valid[1:]],
            [{**valid[0], 'order': '1'}, *valid[1:]],
            [{**valid[0], 'order': 1.0}, *valid[1:]],
            [{**valid[0], 'order': 0}, *valid[1:]],
            [{**valid[0], 'order': 2}, *valid[1:]],
            [{**valid[0], 'order': 99}, *valid[1:]],
        )
        before = self.snapshot()
        for orders in invalid_orders:
            with self.subTest(orders=orders):
                self.assert_invalid(self.post('question_reorder_ajax', {'orders': orders}), before)
        for payload in ({}, {'orders': None}, {'orders': {}}, {'orders': 'all'}):
            with self.subTest(payload=payload):
                self.assert_invalid(self.post('question_reorder_ajax', payload), before)

    def test_publish_requires_explicit_boolean_without_truthiness_coercion(self):
        before = self.snapshot()
        for payload in ({}, {'is_active': 'false'}, {'is_active': 'true'},
                        {'is_active': None}, {'is_active': 0}, {'is_active': 1},
                        {'is_active': []}, {'is_active': {}}):
            with self.subTest(payload=payload):
                self.assert_invalid(self.post('survey_publish_toggle_ajax', payload), before)

    def test_only_creator_and_coowner_can_publish_and_both_boolean_states_work(self):
        for user in (self.owner, self.coowner):
            self.client.force_login(user)
            for active in (True, False):
                with self.subTest(user=user.username, active=active):
                    response = self.post('survey_publish_toggle_ajax', {'is_active': active})
                    self.assert_success(response)
                    self.assertIs(response.json()['is_active'], active)
                    self.survey.refresh_from_db()
                    self.assertIs(self.survey.is_active, active)
        self.client.force_login(self.editor)
        before = self.snapshot()
        response = self.post('survey_publish_toggle_ajax', {'is_active': True})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.snapshot(), before)

    def test_choice_add_only_accepts_single_multiple_and_returns_trimmed_index_zero(self):
        for kind in ('single', 'multiple'):
            with self.subTest(question_type=kind):
                question = Question.objects.create(
                    survey=self.survey, text='Choice question', question_type=kind, options=[],
                )
                response = self.post('choice_add_ajax', {'text': '  First choice  '}, question=question)
                self.assert_success(response)
                self.assertEqual(response.json()['choice'], {'text': 'First choice', 'index': 0})
                question.refresh_from_db()
                self.assertEqual(question.options, ['First choice'])
        for kind, _ in Question.QUESTION_TYPES:
            if kind in ('single', 'multiple'):
                continue
            with self.subTest(question_type=kind):
                question = Question.objects.create(
                    survey=self.survey, text='Not a choice question', question_type=kind, options=['Existing'],
                )
                before = self.snapshot()
                self.assert_invalid(self.post('choice_add_ajax', {'text': 'New'}, question=question), before)
                self.assert_invalid(self.post('choice_delete_ajax', {'index': 0}, question=question), before)

    def test_choice_add_rejects_missing_blank_and_nonstring_text_without_mutation(self):
        before = self.snapshot()
        for payload in ({}, {'text': ''}, {'text': ' \n\t '}, {'text': None},
                        {'text': 1}, {'text': True}, {'text': []}, {'text': {}}):
            with self.subTest(payload=payload):
                self.assert_invalid(self.post('choice_add_ajax', payload), before)

    def test_choice_delete_requires_integer_index_within_bounds_and_allows_zero(self):
        before = self.snapshot()
        for payload in ({}, {'index': None}, {'index': True}, {'index': False},
                        {'index': '0'}, {'index': 0.0}, {'index': -1}, {'index': 2},
                        {'index': []}, {'index': {}}):
            with self.subTest(payload=payload):
                self.assert_invalid(self.post('choice_delete_ajax', payload), before)
        response = self.post('choice_delete_ajax', {'index': 0})
        self.assert_success(response)
        self.assertEqual(response.json()['removed_option'], 'First')
        self.question.refresh_from_db()
        self.assertEqual(self.question.options, ['Second'])

    def test_database_errors_return_generic_json_and_do_not_leave_partial_writes(self):
        before = self.snapshot()
        secret = 'PRIVATE_DATABASE_TRACE table=surveys_question password=example'
        with patch('surveys.views.api.Question.save', side_effect=DatabaseError(secret)):
            for endpoint in ('question_add_ajax', 'question_update_ajax', 'choice_add_ajax', 'choice_delete_ajax'):
                with self.subTest(endpoint=endpoint), self.assertLogs('surveys.views.api', level='ERROR'):
                    response = self.post(endpoint, self.payload(endpoint))
                    self.assert_invalid(response, before, status=500)
                    self.assertNotIn(secret, response.content.decode())
                    self.assertNotIn('Traceback', response.content.decode())

    def test_reorder_database_failure_after_real_bulk_write_rolls_back_all_orders(self):
        before = self.snapshot()
        orders = self.orders()
        original_bulk_update = Question.objects.bulk_update
        written_orders = []

        def fail_after_write(objects, fields, **kwargs):
            original_bulk_update(objects, fields, **kwargs)
            written_orders.extend(self.survey.questions.order_by('order').values_list('pk', 'order'))
            raise DatabaseError('PRIVATE_REORDER_DATABASE_TRACE')

        with patch.object(Question.objects, 'bulk_update', side_effect=fail_after_write) as bulk_update:
            with self.assertLogs('surveys.views.api', level='ERROR'):
                response = self.post('question_reorder_ajax', {'orders': orders})

        bulk_update.assert_called_once()
        self.assertEqual(written_orders, [(item['id'], item['order']) for item in orders])
        self.assertNotEqual(written_orders, [(item['id'], item['order']) for item in before['questions']
                                            if item['survey_id'] == self.survey.pk])
        self.assert_invalid(response, before, status=500)
        self.assertNotIn('PRIVATE_REORDER_DATABASE_TRACE', response.content.decode())

    def test_every_builder_post_requires_csrf_token_including_bodyless_and_multipart(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        before = self.snapshot()
        for endpoint in self.ALL_ENDPOINTS:
            with self.subTest(endpoint=endpoint):
                url = self.url(endpoint)
                if endpoint == 'question_delete_ajax':
                    response = client.post(url)
                elif endpoint == 'question_image_upload_ajax':
                    response = client.post(url, {
                        'image': SimpleUploadedFile('mock.png', b'mocked image bytes', content_type='image/png'),
                    })
                else:
                    response = client.post(url, json.dumps(self.payload(endpoint)), content_type='application/json')
                self.assertEqual(response.status_code, 403)
                self.assertEqual(self.snapshot(), before)
        self.storage.save.assert_not_called()

    def test_legacy_question_urls_hide_deleted_survey_and_cannot_mutate_it(self):
        self.survey.is_deleted = True
        self.survey.save(update_fields=['is_deleted'])
        before = self.snapshot()
        for endpoint in ('question_edit', 'question_delete', 'choice_add'):
            url = reverse(f'surveys:{endpoint}', args=[self.question.pk])
            for method in ('get', 'post'):
                with self.subTest(endpoint=endpoint, method=method):
                    response = getattr(self.client, method)(url, {
                        'text': 'Should not persist', 'question_type': 'single', 'order': 1,
                        'is_required': 'on',
                    })
                    self.assertEqual(response.status_code, 404)
                    self.assertEqual(self.snapshot(), before)

    def test_question_add_request_id_replays_normalized_payload_before_recalculating_default_order(self):
        request_id = str(uuid4())
        first_payload = {
            'request_id': request_id, 'text': '  Câu hỏi mới  ', 'question_type': 'multiple',
            'choices': ['  Blue  ', ' Green '], 'is_required': False,
            'subtitle': 'Explanation', 'media_url': '/media/example.png',
        }
        initial_count = self.survey.questions.count()
        first = self.post('question_add_ajax', first_payload)
        self.assert_success(first)
        question_id = first.json()['question']['id']
        self.assertEqual(self.survey.questions.count(), initial_count + 1)
        receipt = QuestionCreationReceipt.objects.get(
            survey=self.survey, user=self.owner, request_id=UUID(request_id),
        )
        self.assertEqual(receipt.question_id, question_id)

        # A later question can change the append position, even to the integer
        # limit; replay must find the original receipt before computing it.
        Question.objects.create(survey=self.survey, text='Later question', order=2147483647)
        before = self.snapshot()
        receipts_before = list(QuestionCreationReceipt.objects.order_by('pk').values())
        normalized_payload = {
            'media_url': '/media/example.png', 'subtitle': 'Explanation',
            'is_required': False, 'options': ['Blue', 'Green'],
            'question_type': 'multiple', 'text': 'Câu hỏi mới', 'request_id': request_id.upper(),
        }
        replay = self.post('question_add_ajax', normalized_payload)
        self.assert_success(replay)
        self.assertEqual(replay.json()['question']['id'], question_id)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(list(QuestionCreationReceipt.objects.order_by('pk').values()), receipts_before)

    def test_question_add_request_id_explicit_order_zero_is_replayable(self):
        payload = {'request_id': str(uuid4()), 'text': 'Question at zero', 'order': 0}
        first = self.post('question_add_ajax', payload)
        self.assert_success(first)
        before = self.snapshot()
        replay = self.post('question_add_ajax', {
            **payload, 'question_type': 'single', 'is_required': True,
            'options': [], 'subtitle': '', 'media_url': '',
        })
        self.assert_success(replay)
        self.assertEqual(replay.json()['question']['id'], first.json()['question']['id'])
        self.assertEqual(replay.json()['question']['order'], 0)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(QuestionCreationReceipt.objects.count(), 1)

    def test_question_add_request_id_conflicting_valid_payload_returns_409_without_mutation(self):
        payload = {
            'request_id': str(uuid4()), 'text': 'First question', 'question_type': 'single',
            'choices': ['Blue', 'Green'], 'is_required': True, 'order': 1,
            'subtitle': 'Initial subtitle', 'media_url': '/media/initial.png',
        }
        first = self.post('question_add_ajax', payload)
        self.assert_success(first)
        before = self.snapshot()
        receipts_before = list(QuestionCreationReceipt.objects.order_by('pk').values())
        for changed in (
            {'text': 'Different question'}, {'question_type': 'multiple'},
            {'choices': ['Green', 'Blue']}, {'choices': []}, {'is_required': False},
            {'order': 2}, {'subtitle': 'Different subtitle'}, {'media_url': '/media/different.png'},
        ):
            with self.subTest(changed=changed):
                response = self.post('question_add_ajax', {**payload, **changed})
                self.assert_invalid(response, before, status=409)
                self.assertEqual(list(QuestionCreationReceipt.objects.order_by('pk').values()), receipts_before)
        replay = self.post('question_add_ajax', payload)
        self.assert_success(replay)
        self.assertEqual(replay.json()['question']['id'], first.json()['question']['id'])

    def test_question_add_request_id_distinguishes_explicit_and_automatic_order(self):
        payload = {'request_id': str(uuid4()), 'text': 'Automatic position'}
        first = self.post('question_add_ajax', payload)
        self.assert_success(first)
        before = self.snapshot()
        # Even the currently calculated position is a different request when
        # the caller explicitly supplies an order that was originally omitted.
        response = self.post('question_add_ajax', {**payload, 'order': first.json()['question']['order']})
        self.assert_invalid(response, before, status=409)
        self.assertEqual(QuestionCreationReceipt.objects.count(), 1)
        self.assert_success(self.post('question_add_ajax', payload))

    def test_question_add_request_id_deleted_question_keeps_receipt_and_cannot_be_recreated(self):
        payload = {'request_id': str(uuid4()), 'text': 'Deleted creation'}
        first = self.post('question_add_ajax', payload)
        self.assert_success(first)
        created = Question.objects.get(pk=first.json()['question']['id'])
        created_id = created.pk
        self.assert_success(self.client.post(self.url('question_delete_ajax', question=created)))
        self.assertFalse(Question.objects.filter(pk=created_id).exists())
        receipt = QuestionCreationReceipt.objects.get(request_id=UUID(payload['request_id']))
        self.assertIsNone(receipt.question_id)
        before = self.snapshot()
        self.assert_invalid(self.post('question_add_ajax', payload), before, status=409)
        self.assertEqual(QuestionCreationReceipt.objects.count(), 1)
        replacement = self.post('question_add_ajax', {**payload, 'request_id': str(uuid4())})
        self.assert_success(replacement)
        self.assertNotEqual(replacement.json()['question']['id'], created_id)

    def test_question_add_request_id_rejects_invalid_uuid_or_types_without_reserving_key(self):
        before = self.snapshot()
        for request_id in ('', 'not-a-uuid', '123', '12345678-1234-1234-1234-123456789xyz',
                           None, True, False, 1, 1.5, [], {}, [str(uuid4())]):
            with self.subTest(request_id=request_id):
                response = self.post('question_add_ajax', {'text': 'Invalid key', 'request_id': request_id})
                self.assert_invalid(response, before)
                self.assertEqual(QuestionCreationReceipt.objects.count(), 0)

    def test_question_add_request_id_is_scoped_to_both_survey_and_acting_user(self):
        second_survey = Survey.objects.create(title='Second owned survey', creator=self.owner)
        payload = {'request_id': str(uuid4()), 'text': 'Independent creation'}
        owner_response = self.post('question_add_ajax', payload)
        self.assert_success(owner_response)
        other_survey_response = self.post('question_add_ajax', payload, survey=second_survey)
        self.assert_success(other_survey_response)
        self.client.force_login(self.editor)
        editor_response = self.post('question_add_ajax', payload)
        self.assert_success(editor_response)
        ids = {
            owner_response.json()['question']['id'], other_survey_response.json()['question']['id'],
            editor_response.json()['question']['id'],
        }
        self.assertEqual(len(ids), 3)
        self.assertEqual(QuestionCreationReceipt.objects.filter(request_id=UUID(payload['request_id'])).count(), 3)
        before = self.snapshot()
        replay = self.post('question_add_ajax', payload)
        self.assert_success(replay)
        self.assertEqual(replay.json()['question']['id'], editor_response.json()['question']['id'])
        self.client.force_login(self.owner)
        replay = self.post('question_add_ajax', payload)
        self.assert_success(replay)
        self.assertEqual(replay.json()['question']['id'], owner_response.json()['question']['id'])
        self.assertEqual(self.snapshot(), before)

    def test_question_add_request_id_replay_still_requires_current_edit_access(self):
        payload = {'request_id': str(uuid4()), 'text': 'Protected original'}
        owner_response = self.post('question_add_ajax', payload)
        self.assert_success(owner_response)
        self.client.force_login(self.editor)
        editor_response = self.post('question_add_ajax', payload)
        self.assert_success(editor_response)
        SurveyCollaborator.objects.filter(survey=self.survey, user=self.editor).update(role='viewer')
        before = self.snapshot()
        receipts_before = list(QuestionCreationReceipt.objects.order_by('pk').values())
        for user in (self.editor, self.viewer, self.outsider):
            self.client.force_login(user)
            with self.subTest(user=user.username):
                response = self.post('question_add_ajax', payload)
                self.assertEqual(response.status_code, 403)
                self.assertIs(response.json()['success'], False)
                self.assertNotIn('question', response.json())
                self.assertEqual(self.snapshot(), before)
                self.assertEqual(list(QuestionCreationReceipt.objects.order_by('pk').values()), receipts_before)

    def test_question_add_request_id_creation_failure_rolls_back_question_and_receipt_then_allows_retry(self):
        payload = {'request_id': str(uuid4()), 'text': 'Retry after failed creation'}
        before = self.snapshot()
        original_save = Question.save
        inserted_ids = []

        def fail_after_insert(question, *args, **kwargs):
            original_save(question, *args, **kwargs)
            inserted_ids.append(question.pk)
            self.assertTrue(Question.objects.filter(pk=question.pk).exists())
            raise DatabaseError('PRIVATE_IDEMPOTENT_CREATION_TRACE')

        with patch('surveys.views.api.Question.save', new=fail_after_insert):
            with self.assertLogs('surveys.views.api', level='ERROR'):
                response = self.post('question_add_ajax', payload)
        self.assertEqual(len(inserted_ids), 1)
        self.assert_invalid(response, before, status=500)
        self.assertNotIn('PRIVATE_IDEMPOTENT_CREATION_TRACE', response.content.decode())
        self.assertEqual(QuestionCreationReceipt.objects.count(), 0)
        retry = self.post('question_add_ajax', payload)
        self.assert_success(retry)
        question_id = retry.json()['question']['id']
        self.assertEqual(QuestionCreationReceipt.objects.get(request_id=UUID(payload['request_id'])).question_id,
                         question_id)
        replay = self.post('question_add_ajax', payload)
        self.assert_success(replay)
        self.assertEqual(replay.json()['question']['id'], question_id)
        self.assertEqual(self.survey.questions.count(), len([
            item for item in before['questions'] if item['survey_id'] == self.survey.pk
        ]) + 1)

    def test_question_add_without_request_id_keeps_legacy_create_each_time_behavior(self):
        payload = {'text': 'Independent legacy creation'}
        first = self.post('question_add_ajax', payload)
        second = self.post('question_add_ajax', payload)
        self.assert_success(first)
        self.assert_success(second)
        self.assertNotEqual(first.json()['question']['id'], second.json()['question']['id'])
        self.assertEqual(second.json()['question']['order'], first.json()['question']['order'] + 1)
        self.assertEqual(QuestionCreationReceipt.objects.count(), 0)
