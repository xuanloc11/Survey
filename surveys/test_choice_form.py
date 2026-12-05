import copy
import json
from html.parser import HTMLParser
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import resolve, reverse

from .forms import ChoiceForm
from .models import Question, Survey, SurveyCollaborator
from .tokens import parse_survey_token
from .views import questions as question_views


class _ChoiceInputs(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.inputs = []
        self.labels = []
        self.forms = []
        self.links = []
        self.options = []
        self._options_depth = 0
        self._li = None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'input':
            self.inputs.append(attrs)
        elif tag == 'label':
            self.labels.append(attrs)
        elif tag == 'form':
            self.forms.append(attrs)
        elif tag == 'a':
            self.links.append(attrs)
        if tag in ('ol', 'ul') and 'choice-options' in attrs.get('class', '').split():
            self._options_depth += 1
        elif self._options_depth and tag in ('ol', 'ul'):
            self._options_depth += 1
        if tag == 'li' and self._options_depth:
            self._li = []

    def handle_endtag(self, tag):
        if tag == 'li' and self._li is not None:
            self.options.append(''.join(self._li).strip())
            self._li = None
        if tag in ('ol', 'ul') and self._options_depth:
            self._options_depth -= 1

    def handle_data(self, data):
        if self._li is not None:
            self._li.append(data)

    def named(self, name):
        return [attrs for attrs in self.inputs if attrs.get('name') == name]


class ChoiceFormTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.owner = users.create_user('choice-form-owner')
        cls.editor = users.create_user('choice-form-editor')
        cls.coowner = users.create_user('choice-form-coowner')
        cls.viewer = users.create_user('choice-form-viewer')
        cls.outsider = users.create_user('choice-form-outsider')
        cls.survey = Survey.objects.create(creator=cls.owner, title='Choice form survey')
        for actor, role in ((cls.editor, 'editor'), (cls.coowner, 'owner'), (cls.viewer, 'viewer')):
            SurveyCollaborator.objects.create(survey=cls.survey, user=actor, role=role)
        cls.question = Question.objects.create(
            survey=cls.survey, text='A choice question', question_type='single',
            options=['First choice', 'Existing second'], order=1, is_required=False,
            subtitle='Original subtitle', media_url='/media/choice-question.png',
        )

    def setUp(self):
        self.client.force_login(self.owner)
        self.url = reverse('surveys:choice_add', args=[self.question.pk])

    def state(self):
        return {
            'questions': list(Question.objects.order_by('pk').values()),
            'survey': Survey.objects.values().get(pk=self.survey.pk),
        }

    def dom(self, response, *, status=200):
        self.assertEqual(response.status_code, status)
        return _ChoiceInputs(response.content.decode())

    def assert_builder_redirect(self, response):
        self.assertEqual(response.status_code, 302)
        destination = resolve(response.url)
        self.assertEqual(destination.view_name, 'surveys:survey_detail_token')
        self.assertEqual(parse_survey_token(destination.kwargs['token']), self.survey.pk)

    def assert_choice_error(self, response):
        dom = self.dom(response, status=400)
        self.assertTrue(response.context['choice_error'])
        self.assertEqual(dom.named('text'), [])
        self.assertEqual(dom.forms, [])
        self.assertEqual(response.context['options'], [])
        self.assertNotIn('Traceback', response.content.decode())
        return dom

    def assert_only_appended(self, before, expected):
        self.question.refresh_from_db()
        after = self.state()
        self.assertEqual(self.question.options, expected)
        original = before['questions'][0]
        updated = after['questions'][0]
        self.assertEqual({key: value for key, value in updated.items() if key != 'options'}, {
            key: value for key, value in original.items() if key != 'options'
        })
        self.assertEqual(after['survey'], before['survey'])

    def test_get_renders_text_input_and_existing_options(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        dom = _ChoiceInputs(html)
        observed = {
            'text_input': any(field.get('name') == 'text' for field in dom.inputs),
            'existing_options': all(option in html for option in self.question.options),
        }
        self.assertEqual(observed, {'text_input': True, 'existing_options': True})
        self.assertEqual(dom.options, self.question.options)

    def test_get_uses_a_native_text_only_form_with_help_and_no_order_field(self):
        response = self.client.get(self.url)
        dom = self.dom(response)
        form = response.context['form']
        self.assertIsInstance(form, ChoiceForm)
        self.assertFalse(form.is_bound)
        self.assertEqual(set(form.fields), {'text'})
        self.assertEqual(len(dom.named('text')), 1)
        field = dom.named('text')[0]
        self.assertEqual(field.get('type'), 'text')
        self.assertEqual(field.get('id'), 'id_text')
        self.assertIn('required', field)
        self.assertTrue(any(label.get('for') == 'id_text' for label in dom.labels))
        self.assertIn(form['text'].help_text, response.content.decode())
        self.assertEqual(dom.named('order'), [])
        self.assertEqual(response.context['choice_error'], '')

    def test_existing_options_keep_their_saved_order_and_duplicates(self):
        options = ['Third first', 'Repeated', 'Second last', 'Repeated']
        Question.objects.filter(pk=self.question.pk).update(options=options)
        response = self.client.get(self.url)
        self.assertEqual(response.context['options'], options)
        self.assertEqual(self.dom(response).options, options)

    def test_successful_post_appends_trimmed_text_and_redirects_to_builder(self):
        before = self.state()
        response = self.client.post(self.url, {'text': '  New choice\t '})
        self.assert_builder_redirect(response)
        self.assert_only_appended(before, ['First choice', 'Existing second', 'New choice'])

    def test_save_and_add_another_returns_to_a_fresh_form_with_new_option(self):
        response = self.client.post(self.url, {'text': 'Added next', 'add_another': ''})
        self.assertRedirects(response, self.url, fetch_redirect_response=False)
        page = self.client.get(response.url)
        dom = self.dom(page)
        self.assertFalse(page.context['form'].is_bound)
        self.assertFalse(dom.named('text')[0].get('value'))
        self.assertEqual(dom.options, ['First choice', 'Existing second', 'Added next'])

    def test_duplicate_labels_are_appended_instead_of_deduplicated(self):
        before = self.state()
        response = self.client.post(self.url, {'text': '  First choice  '})
        self.assert_builder_redirect(response)
        self.assert_only_appended(before, ['First choice', 'Existing second', 'First choice'])

    def test_null_options_render_empty_without_writes_and_initialize_on_post(self):
        Question.objects.filter(pk=self.question.pk).update(options=None)
        before = self.state()
        page = self.client.get(self.url)
        self.assertEqual(page.context['options'], [])
        self.assertEqual(self.dom(page).options, [])
        self.assertEqual(self.state(), before)
        response = self.client.post(self.url, {'text': 'First saved choice'})
        self.assert_builder_redirect(response)
        self.assert_only_appended(before, ['First saved choice'])

    def test_empty_options_list_accepts_the_first_choice(self):
        Question.objects.filter(pk=self.question.pk).update(options=[])
        page = self.client.get(self.url)
        self.assertEqual(self.dom(page).options, [])
        self.assertEqual(len(self.dom(page).named('text')), 1)
        response = self.client.post(self.url, {'text': 'Initial label'})
        self.assert_builder_redirect(response)
        self.question.refresh_from_db()
        self.assertEqual(self.question.options, ['Initial label'])

    def test_append_preserves_existing_legacy_list_values_without_normalization(self):
        original = ['Legacy', {'old': 'record'}, None, 3, False]
        Question.objects.filter(pk=self.question.pk).update(options=original)
        before = self.state()
        response = self.client.post(self.url, {'text': 'New label'})
        self.assert_builder_redirect(response)
        self.assert_only_appended(before, [*original, 'New label'])

    def test_missing_or_blank_text_returns_bound_friendly_field_error(self):
        before = self.state()
        for value in (None, '', '  ', '\t\r\n', '\u2003\u00a0'):
            with self.subTest(value=repr(value)):
                payload = {} if value is None else {'text': value}
                response = self.client.post(self.url, payload)
                dom = self.dom(response)
                form = response.context['form']
                self.assertTrue(form.is_bound)
                self.assertEqual(set(form.errors), {'text'})
                self.assertEqual(form['text'].value(), value)
                self.assertEqual(str(form.errors['text'][0]), 'Vui lòng nhập nội dung lựa chọn không để trống.')
                self.assertEqual(len(dom.named('text')), 1)
                self.assertEqual(dom.named('text')[0].get('aria-invalid'), 'true')
                self.assertEqual(dom.options, ['First choice', 'Existing second'])
                self.assertEqual(self.state(), before)

    def test_invalid_text_preserves_bound_raw_input_and_existing_options(self):
        response = self.client.post(self.url, {'text': '   '})
        dom = self.dom(response)
        self.assertEqual(dom.named('text')[0].get('value'), '   ')
        self.assertEqual(response.context['form']['text'].value(), '   ')
        self.assertEqual(dom.options, ['First choice', 'Existing second'])

    def test_forged_order_question_and_media_fields_are_ignored(self):
        before = self.state()
        response = self.client.post(self.url, {
            'text': 'Only the appended label', 'order': '-999', 'question_type': 'video',
            'question': '9999', 'survey': '9999', 'subtitle': 'Injected subtitle',
            'media_url': '/media/injected.png', 'is_required': 'on',
            'options': json.dumps(['Replace all options']),
        })
        self.assert_builder_redirect(response)
        self.assert_only_appended(before, ['First choice', 'Existing second', 'Only the appended label'])

    def test_owner_coowner_and_editor_can_read_and_append(self):
        for actor in (self.owner, self.coowner, self.editor):
            with self.subTest(actor=actor.username):
                self.client.force_login(actor)
                page = self.client.get(self.url)
                self.assertEqual(len(self.dom(page).named('text')), 1)
                self.question.refresh_from_db()
                options = list(self.question.options)
                response = self.client.post(self.url, {'text': actor.username})
                self.assert_builder_redirect(response)
                self.question.refresh_from_db()
                self.assertEqual(self.question.options, [*options, actor.username])

    def test_viewer_and_outsider_redirect_before_form_creation_and_never_mutate(self):
        before = self.state()
        with patch('surveys.views.questions.ChoiceForm', side_effect=AssertionError('Unauthorized form creation')) as form:
            for actor in (self.viewer, self.outsider):
                self.client.force_login(actor)
                for method in ('get', 'post'):
                    with self.subTest(actor=actor.username, method=method):
                        response = getattr(self.client, method)(self.url, {'text': 'Unauthorized choice'})
                        self.assert_builder_redirect(response)
                        self.assertEqual(self.state(), before)
        form.assert_not_called()

    def test_anonymous_get_and_post_redirect_to_login(self):
        before = self.state()
        for method in ('get', 'post'):
            with self.subTest(method=method):
                response = getattr(Client(), method)(self.url, {'text': 'Unauthorized choice'})
                self.assertEqual(response.status_code, 302)
                self.assertTrue(response.url.startswith(reverse('surveys:login')))
        self.assertEqual(self.state(), before)

    def test_deleted_survey_is_hidden_for_every_role(self):
        Survey.objects.filter(pk=self.survey.pk).update(is_deleted=True)
        before = self.state()
        for actor in (self.owner, self.editor, self.viewer, self.outsider):
            self.client.force_login(actor)
            for method in ('get', 'post'):
                with self.subTest(actor=actor.username, method=method):
                    response = getattr(self.client, method)(self.url, {'text': 'Cannot append'})
                    self.assertEqual(response.status_code, 404)
                    self.assertEqual(self.state(), before)

    def test_missing_question_is_404_on_get_and_post(self):
        before = self.state()
        url = reverse('surveys:choice_add', args=[self.question.pk + 9999])
        for method in ('get', 'post'):
            with self.subTest(method=method):
                response = getattr(self.client, method)(url, {'text': 'Cannot append'})
                self.assertEqual(response.status_code, 404)
        self.assertEqual(self.state(), before)

    def test_unsupported_question_types_show_friendly_error_and_hide_form(self):
        for kind in ('text', 'upload', 'section', 'description', 'image', 'video', 'unknown'):
            Question.objects.filter(pk=self.question.pk).update(question_type=kind)
            before = self.state()
            for method in ('get', 'post'):
                with self.subTest(kind=kind, method=method):
                    response = getattr(self.client, method)(self.url, {'text': 'Must not append'})
                    self.assert_choice_error(response)
                    self.assertIn('Chỉ câu hỏi chọn một hoặc nhiều đáp án', response.context['choice_error'])
                    self.assertEqual(self.state(), before)

    def test_non_list_legacy_options_return_400_without_iteration_or_mutation(self):
        for options in ({'SECRET_BAD_OPTIONS': 'value'}, 'SECRET_BAD_OPTIONS', 42, 0, True, False, ''):
            Question.objects.filter(pk=self.question.pk).update(options=options)
            before = self.state()
            for method in ('get', 'post'):
                with self.subTest(options=options, method=method):
                    response = getattr(self.client, method)(self.url, {'text': 'Must not append'})
                    self.assert_choice_error(response)
                    self.assertIn('Danh sách lựa chọn hiện tại không hợp lệ', response.context['choice_error'])
                    self.assertFalse(b'SECRET_BAD_OPTIONS' in response.content)
                    self.assertEqual(self.state(), before)

    def test_both_single_and_multiple_questions_accept_appended_options(self):
        for kind in ('single', 'multiple'):
            with self.subTest(kind=kind):
                Question.objects.filter(pk=self.question.pk).update(question_type=kind, options=['Original'])
                response = self.client.post(self.url, {'text': 'New option'})
                self.assert_builder_redirect(response)
                self.question.refresh_from_db()
                self.assertEqual(self.question.options, ['Original', 'New option'])

    def test_native_question_creation_redirects_to_a_working_choice_form(self):
        for kind in ('single', 'multiple'):
            with self.subTest(kind=kind):
                response = self.client.post(reverse('surveys:question_add', args=[self.survey.pk]), {
                    'text': f'Created {kind}', 'question_type': kind, 'order': '3', 'is_required': 'on',
                })
                question = Question.objects.get(survey=self.survey, text=f'Created {kind}')
                expected = reverse('surveys:choice_add', args=[question.pk])
                self.assertRedirects(response, expected, fetch_redirect_response=False)
                self.assertEqual(len(self.dom(self.client.get(expected)).named('text')), 1)
                saved = self.client.post(expected, {'text': 'First answer'})
                self.assert_builder_redirect(saved)
                question.refresh_from_db()
                self.assertEqual(question.options, ['First answer'])

    def test_changed_locked_question_type_is_rejected_before_save(self):
        before = self.state()
        locked = copy.copy(self.question)
        locked.question_type = 'text'
        actual_get = question_views.get_object_or_404
        locks = []

        def read_locked(target, *args, **kwargs):
            if getattr(getattr(target, 'query', None), 'select_for_update', False):
                locks.append(target.model.__name__)
                if target.model is Question:
                    return locked
            return actual_get(target, *args, **kwargs)

        with patch('surveys.views.questions.get_object_or_404', side_effect=read_locked):
            with patch.object(Question, 'save', side_effect=AssertionError('Changed type must not save')) as save:
                response = self.client.post(self.url, {'text': 'Do not append'})
        self.assert_choice_error(response)
        self.assertEqual(locks, ['Survey', 'Question'])
        save.assert_not_called()
        self.assertEqual(self.state(), before)

    def test_changed_locked_options_shape_is_rejected_before_save(self):
        before = self.state()
        actual_get = question_views.get_object_or_404
        for options in ({'concurrent': 'value'}, 'concurrent-string', False):
            locked = copy.copy(self.question)
            locked.options = options

            def read_locked(target, *args, **kwargs):
                if getattr(getattr(target, 'query', None), 'select_for_update', False) and target.model is Question:
                    return locked
                return actual_get(target, *args, **kwargs)

            with self.subTest(options=options), patch('surveys.views.questions.get_object_or_404', side_effect=read_locked):
                with patch.object(Question, 'save', side_effect=AssertionError('Changed shape must not save')) as save:
                    response = self.client.post(self.url, {'text': 'Do not append'})
            self.assert_choice_error(response)
            save.assert_not_called()
            self.assertEqual(self.state(), before)

    def test_post_appends_to_latest_locked_options_instead_of_stale_initial_list(self):
        actual_get = question_views.get_object_or_404

        def read_latest(target, *args, **kwargs):
            if getattr(getattr(target, 'query', None), 'select_for_update', False) and target.model is Question:
                Question.objects.filter(pk=self.question.pk).update(options=['Latest concurrent option'])
            return actual_get(target, *args, **kwargs)

        with patch('surveys.views.questions.get_object_or_404', side_effect=read_latest):
            response = self.client.post(self.url, {'text': 'Appended afterwards'})
        self.assert_builder_redirect(response)
        self.question.refresh_from_db()
        self.assertEqual(self.question.options, ['Latest concurrent option', 'Appended afterwards'])

    def test_form_and_ajax_share_whitespace_trimming_and_allow_duplicates(self):
        text = ' \t\u2003Đáp án mới\u00a0 '
        first = self.client.post(self.url, {'text': text})
        self.assert_builder_redirect(first)
        ajax = self.client.post(
            reverse('surveys:choice_add_ajax', args=[self.question.pk]),
            json.dumps({'text': text}), content_type='application/json',
        )
        self.assertEqual(ajax.status_code, 200)
        self.assertIs(ajax.json()['success'], True)
        self.question.refresh_from_db()
        self.assertEqual(self.question.options, ['First choice', 'Existing second', 'Đáp án mới', 'Đáp án mới'])

    def test_long_choice_text_is_preserved_without_inventing_a_legacy_order_or_length_cap(self):
        text = 'Lựa chọn ' + 'dài' * 400
        response = self.client.post(self.url, {'text': text, 'add_another': '1'})
        self.assertRedirects(response, self.url, fetch_redirect_response=False)
        self.question.refresh_from_db()
        self.assertEqual(self.question.options[-1], text)
        self.assertEqual(self.dom(self.client.get(self.url)).options[-1], text)

    def test_saved_labels_and_question_text_are_escaped_in_the_page(self):
        dangerous = '<script>CHOICE_FORM_XSS</script>'
        Question.objects.filter(pk=self.question.pk).update(text=dangerous, options=[dangerous, 'Safe & sound'])
        response = self.client.get(self.url)
        dom = self.dom(response)
        self.assertNotIn(dangerous.encode(), response.content)
        self.assertEqual(dom.options, [dangerous, 'Safe & sound'])
        added = self.client.post(self.url, {'text': dangerous, 'add_another': '1'})
        self.assertRedirects(added, self.url, fetch_redirect_response=False)
        page = self.client.get(self.url)
        self.assertNotIn(dangerous.encode(), page.content)
        self.assertEqual(self.dom(page).options, [dangerous, 'Safe & sound', dangerous])

    def test_csrf_is_required_for_choice_post(self):
        before = self.state()
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        response = client.post(self.url, {'text': 'Must not save'})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.state(), before)

    def test_get_does_not_write_database_or_session(self):
        before, session = self.state(), dict(self.client.session)
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(self.client.get(self.url).status_code, 200)
        writes = [query['sql'] for query in queries if query['sql'].lstrip().upper().startswith(('INSERT ', 'UPDATE ', 'DELETE '))]
        self.assertEqual(writes, [])
        self.assertEqual(self.state(), before)
        self.assertEqual(dict(self.client.session), session)
