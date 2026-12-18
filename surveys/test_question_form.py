import copy
from collections import Counter
from html.parser import HTMLParser
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.template.loader import render_to_string
from django.test import Client, RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import resolve, reverse

from .forms import QuestionForm
from .models import Question, Response, ResponseAttachment, Survey, SurveyCollaborator
from .tokens import parse_survey_token


class _QuestionTypeSelect(HTMLParser):
    def __init__(self, html, name='question_type'):
        super().__init__()
        self.name = name
        self.attrs = {}
        self.options = []
        self.inputs = []
        self.labels = []
        self.ids = set()
        self.textareas = {}
        self._in_question_type = False
        self._group = None
        self._option = None
        self._textarea = None
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if attrs.get('id'):
            self.ids.add(attrs['id'])
        if tag == 'input':
            self.inputs.append(attrs)
        elif tag == 'label':
            self.labels.append(attrs)
        elif tag == 'textarea':
            self._textarea = attrs.get('name')
            if self._textarea:
                self.textareas[self._textarea] = []
        if tag == 'select':
            self._in_question_type = attrs.get('name') == self.name
            if self._in_question_type:
                self.attrs = attrs
        elif tag == 'optgroup' and self._in_question_type:
            self._group = attrs.get('label')
        elif tag == 'option' and self._in_question_type:
            attrs['group'] = self._group
            attrs['label'] = ''
            self.options.append(attrs)
            self._option = attrs

    def handle_endtag(self, tag):
        if tag == 'select':
            self._in_question_type = False
            self._group = None
        elif tag == 'optgroup':
            self._group = None
        elif tag == 'option':
            self._option = None
        elif tag == 'textarea':
            self._textarea = None

    def handle_data(self, data):
        if self._option is not None:
            self._option['label'] += data
        if self._textarea:
            self.textareas[self._textarea].append(data)

    @property
    def selected(self):
        return [option.get('value') for option in self.options if 'selected' in option]

    @property
    def effective_selected(self):
        return self.selected or [self.options[0].get('value')]

    def successful_controls(self):
        data = {}
        for field in self.inputs:
            if not field.get('name') or 'disabled' in field:
                continue
            kind = field.get('type', 'text')
            if kind in ('submit', 'reset', 'button', 'file'):
                continue
            if kind in ('checkbox', 'radio') and 'checked' not in field:
                continue
            data[field['name']] = field.get('value', 'on' if kind in ('checkbox', 'radio') else '')
        data.update({name: ''.join(value) for name, value in self.textareas.items()})
        data[self.name] = self.effective_selected[0]
        return data


class QuestionFormTests(TestCase):
    types = ('text', 'single', 'multiple', 'upload', 'section', 'description', 'image', 'video')

    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.owner = users.create_user('question-form-owner')
        cls.editor = users.create_user('question-form-editor')
        cls.coowner = users.create_user('question-form-coowner')
        cls.viewer = users.create_user('question-form-viewer')
        cls.outsider = users.create_user('question-form-outsider')
        cls.respondent = users.create_user('question-form-respondent')
        cls.survey = Survey.objects.create(creator=cls.owner, title='Native question form types')
        for actor, role in ((cls.editor, 'editor'), (cls.coowner, 'owner'), (cls.viewer, 'viewer')):
            SurveyCollaborator.objects.create(survey=cls.survey, user=actor, role=role)
        cls.questions = {}
        for index, kind in enumerate(cls.types, 1):
            cls.questions[kind] = Question.objects.create(
                survey=cls.survey, text=f'Existing {kind} question', question_type=kind, order=index,
                is_required=bool(index % 2), options=['Saved first', 'Saved second'],
                subtitle=f'Original {kind} subtitle', media_url=f'/media/original-{kind}.png',
                correct_answers=['Saved correct answer'], score=index + 2,
            )
        cls.upload = cls.questions['upload']
        cls.description = cls.questions['description']
        cls.response = Response.objects.create(
            survey=cls.survey, respondent=cls.respondent,
            response_data={str(question.pk): [f'Historical answer for {kind}'] for kind, question in cls.questions.items()},
        )
        cls.attachment = ResponseAttachment.objects.create(
            response=cls.response, question=cls.upload,
            file='response_uploads/native-question-form.png', original_name='historical-answer.png',
            content_type='image/png',
        )

    def setUp(self):
        self.client.force_login(self.owner)
        self.create_url = reverse('surveys:question_add', args=[self.survey.pk])

    def edit_url(self, question=None):
        return reverse('surveys:question_edit', args=[(question or self.upload).pk])

    def state(self):
        return {
            'questions': list(Question.objects.order_by('pk').values()),
            'survey': Survey.objects.values().get(pk=self.survey.pk),
            'responses': list(Response.objects.order_by('pk').values()),
            'attachments': list(ResponseAttachment.objects.order_by('pk').values()),
        }

    def payload(self, question=None, **changes):
        question = Question.objects.get(pk=(question or self.upload).pk)
        data = {
            'text': question.text, 'question_type': question.question_type,
            'order': str(question.order),
        }
        if question.is_required:
            data['is_required'] = 'on'
        data.update(changes)
        return data

    def dom(self, response, *, name='question_type'):
        self.assertEqual(response.status_code, 200)
        dom = _QuestionTypeSelect(response.content.decode(), name=name)
        self.assertTrue(dom.options)
        return dom

    def assert_builder_redirect(self, response):
        self.assertEqual(response.status_code, 302)
        destination = resolve(response.url)
        self.assertEqual(destination.view_name, 'surveys:survey_detail_token')
        self.assertEqual(parse_survey_token(destination.kwargs['token']), self.survey.pk)

    def assert_choice_set(self, dom):
        self.assertEqual(Counter(option.get('value') for option in dom.options), Counter(('', *self.types)))
        self.assertEqual(dom.options[0]['value'], '')
        self.assertEqual(dom.options[0]['label'], 'Chọn loại câu hỏi')
        self.assertIsNone(dom.options[0]['group'])
        self.assertEqual({
            group: [option['value'] for option in dom.options if option['group'] == group]
            for group in ('Câu hỏi', 'Nội dung')
        }, {
            'Câu hỏi': ['text', 'single', 'multiple', 'upload'],
            'Nội dung': ['section', 'description', 'image', 'video'],
        })
        labels = dict(Question.QUESTION_TYPES)
        self.assertEqual({option['value']: option['label'] for option in dom.options if option['value']}, labels)

    def assert_participation_unchanged(self, before):
        after = self.state()
        for key in ('survey', 'responses', 'attachments'):
            self.assertEqual(after[key], before[key])

    def selected_type(self, question):
        return self.dom(self.client.get(self.edit_url(question))).selected

    def test_upload_edit_get_selects_the_existing_upload_type(self):
        self.assertEqual(self.selected_type(self.upload), ['upload'])

    def test_description_edit_get_selects_description_instead_of_section(self):
        self.assertEqual(self.selected_type(self.description), ['description'])

    def test_every_saved_type_appears_once_and_is_selected_in_its_group(self):
        for kind, question in self.questions.items():
            with self.subTest(kind=kind):
                response = self.client.get(self.edit_url(question))
                dom = self.dom(response)
                self.assert_choice_set(dom)
                self.assertEqual(dom.selected, [kind])
                self.assertEqual(response.context['form']['question_type'].value(), kind)

    def test_create_get_keeps_single_default_and_includes_required_placeholder(self):
        response = self.client.get(self.create_url)
        dom = self.dom(response)
        self.assert_choice_set(dom)
        self.assertEqual(dom.selected, ['single'])
        self.assertTrue(response.context['form'].fields['question_type'].required)
        self.assertEqual(Question._meta.get_field('question_type').default, 'single')

    def test_native_select_keeps_required_id_label_and_widget_class(self):
        dom = self.dom(self.client.get(self.edit_url()))
        self.assertEqual(dom.attrs.get('name'), 'question_type')
        self.assertEqual(dom.attrs.get('id'), 'id_question_type')
        self.assertIn('required', dom.attrs)
        self.assertIn('form-select', dom.attrs.get('class', '').split())
        self.assertTrue(any(label.get('for') == 'id_question_type' for label in dom.labels))

    def test_unchanged_browser_controls_preserve_all_types_and_related_metadata(self):
        for kind, question in self.questions.items():
            with self.subTest(kind=kind):
                before = self.state()
                dom = self.dom(self.client.get(self.edit_url(question)))
                data = dom.successful_controls()
                self.assertEqual(data['question_type'], kind)
                response = self.client.post(self.edit_url(question), data)
                self.assert_builder_redirect(response)
                self.assertEqual(self.state(), before)

    def test_other_field_error_retains_upload_and_description_selection(self):
        for question in (self.upload, self.description):
            with self.subTest(kind=question.question_type):
                before = self.state()
                response = self.client.post(self.edit_url(question), self.payload(question, text=''))
                dom = self.dom(response)
                form = response.context['form']
                self.assertTrue(form.is_bound)
                self.assertEqual(set(form.errors), {'text'})
                self.assertEqual(dom.selected, [question.question_type])
                self.assert_choice_set(dom)
                self.assertEqual(self.state(), before)

    def test_invalid_edit_type_uses_placeholder_and_does_not_save_other_fields(self):
        before = self.state()
        for kind in (None, '', 'unknown', '\"><script>QUESTION_TYPE_XSS</script>'):
            with self.subTest(kind=kind):
                data = self.payload(text='Must not save', order='19', question_type=kind)
                if kind is None:
                    data.pop('question_type')
                response = self.client.post(self.edit_url(), data)
                dom = self.dom(response)
                self.assertEqual(set(response.context['form'].errors), {'question_type'})
                self.assertEqual(dom.effective_selected, [''])
                self.assert_choice_set(dom)
                self.assertEqual(dom.attrs.get('aria-invalid'), 'true')
                self.assertNotIn(b'<script>QUESTION_TYPE_XSS</script>', response.content)
                self.assertEqual(self.state(), before)

    def test_invalid_create_type_uses_placeholder_and_creates_no_question(self):
        before = self.state()
        for kind in (None, '', 'unknown'):
            with self.subTest(kind=kind):
                data = {'text': 'Must not create', 'order': '20', 'question_type': kind}
                if kind is None:
                    data.pop('question_type')
                response = self.client.post(self.create_url, data)
                dom = self.dom(response)
                self.assertEqual(set(response.context['form'].errors), {'question_type'})
                self.assertEqual(dom.effective_selected, [''])
                self.assertEqual(self.state(), before)

    def test_every_type_can_be_created_with_its_existing_redirect(self):
        before = self.state()
        for index, kind in enumerate(self.types, 1):
            with self.subTest(kind=kind):
                response = self.client.post(self.create_url, {
                    'text': f'New native {kind}', 'question_type': kind, 'order': str(index + 20),
                    'is_required': 'on',
                })
                created = Question.objects.get(survey=self.survey, text=f'New native {kind}')
                self.assertEqual(created.question_type, kind)
                self.assertEqual(created.options, [])
                if kind in ('single', 'multiple'):
                    self.assertRedirects(
                        response, reverse('surveys:choice_add', args=[created.pk]), fetch_redirect_response=False,
                    )
                else:
                    self.assert_builder_redirect(response)
        self.assertEqual(Question.objects.count(), len(before['questions']) + len(self.types))
        self.assert_participation_unchanged(before)

    def test_prefixed_native_select_uses_prefixed_name_id_and_saved_type(self):
        form = QuestionForm(instance=self.upload, prefix='editor')
        request = RequestFactory().get(self.edit_url())
        request.user = self.owner
        html = render_to_string(
            'surveys/question/question_form.html',
            {'form': form, 'question': self.upload, 'survey': self.survey, 'title': 'Edit question'}, request=request,
        )
        dom = _QuestionTypeSelect(html, name='editor-question_type')
        self.assert_choice_set(dom)
        self.assertEqual(dom.selected, ['upload'])
        self.assertEqual(dom.attrs.get('id'), 'id_editor-question_type')
        self.assertEqual(dom.attrs.get('name'), 'editor-question_type')
        self.assertIn('required', dom.attrs)
        self.assertTrue(any(label.get('for') == 'id_editor-question_type' for label in dom.labels))

    def test_prefixed_invalid_type_has_matching_native_error_aria_ids(self):
        data = {f'editor-{key}': value for key, value in self.payload(question_type='').items()}
        form = QuestionForm(data, instance=self.upload, prefix='editor')
        self.assertFalse(form.is_valid())
        request = RequestFactory().post(self.edit_url())
        request.user = self.owner
        html = render_to_string(
            'surveys/question/question_form.html',
            {'form': form, 'question': self.upload, 'survey': self.survey, 'title': 'Edit question'}, request=request,
        )
        dom = _QuestionTypeSelect(html, name='editor-question_type')
        self.assertEqual(dom.effective_selected, [''])
        self.assertEqual(dom.attrs.get('aria-invalid'), 'true')
        self.assertIn('required', dom.attrs)
        descriptions = dom.attrs.get('aria-describedby', '').split()
        self.assertIn('id_editor-question_type_error', descriptions)
        for reference in descriptions:
            self.assertIn(reference, dom.ids)

    def test_grouping_does_not_mutate_shared_model_or_base_field_choices(self):
        model_choices = copy.deepcopy(Question.QUESTION_TYPES)
        field_choices = copy.deepcopy(list(Question._meta.get_field('question_type').choices))
        base_choices = copy.deepcopy(list(QuestionForm.base_fields['question_type'].choices))
        first = QuestionForm(instance=self.upload)
        first.fields['question_type'].choices = [('', 'Changed only on this form')]
        second = QuestionForm(instance=self.description, prefix='second')
        third = QuestionForm()
        for form in (second, third):
            dom = _QuestionTypeSelect(str(form['question_type']), name=form['question_type'].html_name)
            self.assert_choice_set(dom)
        self.assertEqual(Question.QUESTION_TYPES, model_choices)
        self.assertEqual(list(Question._meta.get_field('question_type').choices), field_choices)
        self.assertEqual(list(QuestionForm.base_fields['question_type'].choices), base_choices)
        self.assertEqual(tuple(value for value, _ in Question.QUESTION_TYPES), self.types)

    def test_owner_editor_and_coowner_can_edit_upload_without_changing_its_type(self):
        for actor in (self.owner, self.editor, self.coowner):
            with self.subTest(actor=actor.username):
                self.client.force_login(actor)
                before = self.state()
                self.assertEqual(self.selected_type(self.upload), ['upload'])
                response = self.client.post(self.edit_url(), self.payload(text=f'Edited by {actor.username}'))
                self.assert_builder_redirect(response)
                self.upload.refresh_from_db()
                self.assertEqual(self.upload.question_type, 'upload')
                self.assertEqual(self.upload.text, f'Edited by {actor.username}')
                self.assert_participation_unchanged(before)

    def test_owner_editor_and_coowner_can_create_upload_questions(self):
        before = self.state()
        for actor in (self.owner, self.editor, self.coowner):
            with self.subTest(actor=actor.username):
                self.client.force_login(actor)
                self.assertEqual(self.client.get(self.create_url).status_code, 200)
                response = self.client.post(self.create_url, {
                    'text': f'Created by {actor.username}', 'question_type': 'upload', 'order': '24',
                })
                self.assert_builder_redirect(response)
                created = Question.objects.get(survey=self.survey, text=f'Created by {actor.username}')
                self.assertEqual(created.question_type, 'upload')
        self.assert_participation_unchanged(before)

    def test_viewer_and_outsider_cannot_edit_or_create(self):
        before = self.state()
        with patch('surveys.views.questions.QuestionForm', side_effect=AssertionError('Unauthorized form creation')) as form:
            for actor in (self.viewer, self.outsider):
                self.client.force_login(actor)
                for method in ('get', 'post'):
                    with self.subTest(actor=actor.username, method=method):
                        edit = getattr(self.client, method)(self.edit_url(), self.payload(text='Unauthorized edit'))
                        self.assert_builder_redirect(edit)
                        create = getattr(self.client, method)(self.create_url, self.payload(text='Unauthorized creation'))
                        self.assertRedirects(
                            create, reverse('surveys:survey_detail', args=[self.survey.pk]), fetch_redirect_response=False,
                        )
                        self.assertEqual(self.state(), before)
        form.assert_not_called()

    def test_anonymous_edit_and_create_require_login(self):
        before = self.state()
        for url in (self.edit_url(), self.create_url):
            for method in ('get', 'post'):
                with self.subTest(url=url, method=method):
                    response = getattr(Client(), method)(url, self.payload())
                    self.assertEqual(response.status_code, 302)
                    self.assertTrue(response.url.startswith(reverse('surveys:login')))
        self.assertEqual(self.state(), before)

    def test_deleted_survey_hides_both_forms_for_all_roles(self):
        Survey.objects.filter(pk=self.survey.pk).update(is_deleted=True)
        before = self.state()
        for actor in (self.owner, self.editor, self.viewer, self.outsider):
            self.client.force_login(actor)
            for url in (self.edit_url(), self.create_url):
                for method in ('get', 'post'):
                    with self.subTest(actor=actor.username, url=url, method=method):
                        response = getattr(self.client, method)(url, self.payload())
                        self.assertEqual(response.status_code, 404)
                        self.assertEqual(self.state(), before)

    def test_missing_question_is_404_for_edit_get_and_post(self):
        before = self.state()
        url = reverse('surveys:question_edit', args=[self.upload.pk + 9999])
        for method in ('get', 'post'):
            with self.subTest(method=method):
                self.assertEqual(getattr(self.client, method)(url, self.payload()).status_code, 404)
        self.assertEqual(self.state(), before)

    def test_csrf_is_required_for_both_question_posts(self):
        before = self.state()
        for url in (self.edit_url(), self.create_url):
            with self.subTest(url=url):
                client = Client(enforce_csrf_checks=True)
                client.force_login(self.owner)
                self.assertEqual(client.post(url, self.payload()).status_code, 403)
        self.assertEqual(self.state(), before)

    def test_valid_native_csrf_token_allows_unchanged_edit(self):
        before = self.state()
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        dom = self.dom(client.get(self.edit_url()))
        data = dom.successful_controls()
        self.assertTrue(data.get('csrfmiddlewaretoken'))
        response = client.post(self.edit_url(), data)
        self.assert_builder_redirect(response)
        self.assertEqual(self.state(), before)

    def test_get_is_read_only_for_questions_answers_attachments_and_session(self):
        before, session = self.state(), dict(self.client.session)
        with CaptureQueriesContext(connection) as queries:
            for url in (self.create_url, self.edit_url(self.upload), self.edit_url(self.description)):
                self.assertEqual(self.client.get(url).status_code, 200)
        writes = [query['sql'] for query in queries if query['sql'].lstrip().upper().startswith(('INSERT ', 'UPDATE ', 'DELETE '))]
        self.assertEqual(writes, [])
        self.assertEqual(self.state(), before)
        self.assertEqual(dict(self.client.session), session)
