import tempfile
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import connection
from django.template.loader import render_to_string
from django.test import Client, RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import resolve, reverse

from .forms import SurveyForm
from .models import Question, Response, Survey, SurveyCollaborator
from .tokens import make_survey_token, parse_survey_token


class _ResponseLimitDOM(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.inputs = []
        self.ids = set()
        self.labels = []
        self.help_text = []
        self._help_depth = 0
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if self._help_depth:
            if tag not in ('input', 'img', 'br', 'hr', 'meta', 'link'):
                self._help_depth += 1
        elif attrs.get('id', '').endswith('max_responses_help'):
            self._help_depth = 1
        if attrs.get('id'):
            self.ids.add(attrs['id'])
        if tag == 'input':
            self.inputs.append(attrs)
        elif tag == 'label':
            self.labels.append(attrs)

    def handle_endtag(self, tag):
        if self._help_depth:
            self._help_depth -= 1

    def handle_data(self, data):
        if self._help_depth:
            self.help_text.append(data)

    def input(self, name='max_responses'):
        matches = [attrs for attrs in self.inputs if attrs.get('name') == name]
        if len(matches) != 1:
            raise AssertionError(f'Expected one input named {name!r}, found {len(matches)}')
        return matches[0]

    @property
    def help(self):
        return ' '.join(''.join(self.help_text).split())


class SurveyResponseLimitTests(TestCase):
    help_text = (
        'Để trống để không giới hạn. Nếu đặt giới hạn, nhập số nguyên từ 1 trở lên. '
        'Khảo sát tạm dừng nhận phản hồi khi đạt giới hạn.'
    )

    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.owner = users.create_user('limit-owner')
        cls.editor = users.create_user('limit-editor')
        cls.coowner = users.create_user('limit-coowner')
        cls.viewer = users.create_user('limit-viewer')
        cls.outsider = users.create_user('limit-outsider')
        cls.respondent = users.create_user('limit-respondent')
        cls.survey = Survey.objects.create(
            creator=cls.owner, title='Response limit settings', description='Original description',
            max_responses=7, is_active=True, one_response_only=False,
        )
        for actor, role in ((cls.editor, 'editor'), (cls.coowner, 'owner'), (cls.viewer, 'viewer')):
            SurveyCollaborator.objects.create(survey=cls.survey, user=actor, role=role)
        cls.question = Question.objects.create(
            survey=cls.survey, text='A question', question_type='text', is_required=True, order=1,
        )
        cls.maximum = connection.ops.integer_field_range(
            Survey._meta.get_field('max_responses').get_internal_type(),
        )[1]

    def setUp(self):
        self.media_root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=self.media_root))
        self.mail = self.enterContext(patch('surveys.views.take.send_mail'))
        self.captcha = self.enterContext(patch('surveys.views.take.requests.post'))
        self.storage = Survey._meta.get_field('header_image').storage
        self.client.force_login(self.owner)
        self.edit_url = reverse('surveys:survey_edit', args=[self.survey.pk])
        self.builder_url = reverse('surveys:survey_detail_token', args=[make_survey_token(self.survey.pk)])
        self.create_url = reverse('surveys:survey_create')
        self.take_url = reverse('surveys:survey_take', args=[self.survey.pk])

    def payload(self, **changes):
        survey = Survey.objects.get(pk=self.survey.pk)
        data = {
            'title': survey.title, 'description': survey.description, 'is_active': 'on',
            'starts_at': '', 'expires_at': '', 'password': '', 'whitelist_emails': '',
            'allow_review_response': 'on',
            'max_responses': '' if survey.max_responses is None else str(survey.max_responses),
        }
        data.update(changes)
        return data

    def form(self, value, *, existing=True, **changes):
        instance = Survey.objects.get(pk=self.survey.pk) if existing else None
        return SurveyForm(self.payload(max_responses=value, **changes), instance=instance)

    def row(self):
        return Survey.objects.values().get(pk=self.survey.pk)

    def upload(self):
        stream = BytesIO()
        with Image.new('RGB', (2, 2), 'blue') as image:
            image.save(stream, format='PNG')
        return SimpleUploadedFile('limit-header.png', stream.getvalue(), content_type='image/png')

    def invalid_values(self):
        return ('0', '-1', '-9', '1.5', 'not-a-number', str(self.maximum + 1), '9' * 100)

    def assert_builder_redirect(self, response, survey_pk=None):
        self.assertEqual(response.status_code, 302)
        destination = resolve(response.url)
        self.assertEqual(destination.view_name, 'surveys:survey_detail_token')
        self.assertEqual(parse_survey_token(destination.kwargs['token']), survey_pk or self.survey.pk)

    def dom(self, response):
        self.assertEqual(response.status_code, 200)
        return _ResponseLimitDOM(response.content.decode())

    def assert_native_field(self, dom, *, name='max_responses', value='', invalid=False):
        field = dom.input(name)
        field_id = f'id_{name}'
        self.assertEqual(field.get('type'), 'number')
        self.assertEqual(field.get('id'), field_id)
        self.assertEqual(field.get('min'), '1')
        self.assertEqual(field.get('value', ''), value)
        self.assertIn(f'{field_id}_help', (field.get('aria-describedby') or '').split())
        self.assertIn(f'{field_id}_help', dom.ids)
        self.assertTrue(any(label.get('for') == field_id for label in dom.labels))
        self.assertIn(self.help_text, dom.help)
        if invalid:
            self.assertEqual(field.get('aria-invalid'), 'true')

    def test_form_rejects_newly_submitted_zero(self):
        form = SurveyForm({'title': 'Response limit settings', 'max_responses': '0'})
        self.assertFalse(form.is_valid())
        self.assertIn('max_responses', form.errors)

    def test_negative_limit_has_only_the_positive_minimum_error(self):
        form = self.form('-1')
        self.assertFalse(form.is_valid())
        errors = form.errors.as_data()['max_responses']
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0].code, 'min_value')
        self.assertEqual(errors[0].params['limit_value'], 1)
        minima = [validator.limit_value for validator in form.fields['max_responses'].validators if isinstance(validator, MinValueValidator)]
        self.assertEqual(minima, [1])
        self.assertEqual(form.fields['max_responses'].min_value, 1)

    def test_new_and_existing_forms_reject_invalid_integer_limits(self):
        for existing in (False, True):
            for value in self.invalid_values():
                with self.subTest(existing=existing, value=value):
                    form = self.form(value, existing=existing)
                    self.assertFalse(form.is_valid())
                    self.assertEqual(set(form.errors), {'max_responses'})
                    self.assertEqual(form['max_responses'].value(), value)

    def test_empty_inputs_clean_to_unlimited(self):
        for existing in (False, True):
            for value in ('', None):
                with self.subTest(existing=existing, value=repr(value)):
                    form = self.form(value, existing=existing)
                    self.assertTrue(form.is_valid(), form.errors.as_text())
                    self.assertIsNone(form.cleaned_data['max_responses'])

    def test_positive_whole_numbers_include_the_existing_backend_maximum(self):
        for value in (1, 2, 100, 2147483647, self.maximum):
            with self.subTest(value=value):
                form = self.form(str(value), existing=False)
                self.assertTrue(form.is_valid(), form.errors.as_text())
                self.assertEqual(form.cleaned_data['max_responses'], value)

    def test_backend_maximum_validator_is_preserved_and_rejects_overflow(self):
        form = self.form(str(self.maximum + 1))
        self.assertFalse(form.is_valid())
        errors = form.errors.as_data()['max_responses']
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0].code, 'max_value')
        self.assertEqual(errors[0].params['limit_value'], self.maximum)
        model_maxima = [
            validator.limit_value for validator in Survey._meta.get_field('max_responses').validators
            if isinstance(validator, MaxValueValidator)
        ]
        self.assertIn(self.maximum, model_maxima)

    def test_unrelated_edit_keeps_the_saved_positive_cap(self):
        response = self.client.post(self.edit_url, self.payload(
            title='Renamed capped survey', description='Changed description',
        ))
        self.assert_builder_redirect(response)
        self.survey.refresh_from_db()
        self.assertEqual(self.survey.max_responses, 7)
        self.assertEqual(self.survey.title, 'Renamed capped survey')

    def test_successful_blank_edit_stores_none(self):
        response = self.client.post(self.edit_url, self.payload(max_responses=''))
        self.assert_builder_redirect(response)
        self.survey.refresh_from_db()
        self.assertIsNone(self.survey.max_responses)

    def test_legacy_zero_is_displayed_as_blank_on_both_get_screens(self):
        Survey.objects.filter(pk=self.survey.pk).update(max_responses=0)
        before = self.row()
        for url, form_key in ((self.edit_url, 'form'), (self.builder_url, 'settings_form')):
            with self.subTest(url=url):
                response = self.client.get(url)
                dom = self.dom(response)
                self.assert_native_field(dom)
                self.assertIsNone(response.context[form_key]['max_responses'].value())
        self.assertEqual(self.row(), before)

    def test_legacy_normalization_preserves_explicit_positive_initial_override(self):
        Survey.objects.filter(pk=self.survey.pk).update(max_responses=0)
        form = SurveyForm(instance=Survey.objects.get(pk=self.survey.pk), initial={'max_responses': 9})
        self.assertEqual(form['max_responses'].value(), 9)
        self.assertEqual(Survey.objects.get(pk=self.survey.pk).max_responses, 0)

    def test_legacy_zero_still_allows_submissions_at_runtime(self):
        Survey.objects.filter(pk=self.survey.pk).update(max_responses=0)
        Response.objects.bulk_create([Response(survey=self.survey) for _ in range(3)])
        respondent = Client()
        respondent.force_login(self.respondent)
        response = respondent.post(self.take_url, {f'question_{self.question.pk}': 'Allowed without a cap'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Response.objects.filter(survey=self.survey).count(), 4)
        self.survey.refresh_from_db()
        self.assertEqual(self.survey.max_responses, 0)
        self.mail.assert_not_called()
        self.captcha.assert_not_called()

    def test_successful_blank_edit_normalizes_legacy_zero_to_none(self):
        Survey.objects.filter(pk=self.survey.pk).update(max_responses=0)
        response = self.client.post(self.edit_url, self.payload(max_responses='', title='Normalized zero'))
        self.assert_builder_redirect(response)
        self.survey.refresh_from_db()
        self.assertIsNone(self.survey.max_responses)
        self.assertEqual(self.survey.title, 'Normalized zero')

    def test_failed_unrelated_edit_does_not_normalize_legacy_zero(self):
        Survey.objects.filter(pk=self.survey.pk).update(max_responses=0)
        before = self.row()
        response = self.client.post(self.edit_url, self.payload(title='', max_responses=''))
        dom = self.dom(response)
        self.assertEqual(set(response.context['form'].errors), {'title'})
        self.assert_native_field(dom)
        self.assertEqual(self.row(), before)

    def test_explicit_zero_is_invalid_even_for_a_saved_legacy_zero(self):
        Survey.objects.filter(pk=self.survey.pk).update(max_responses=0)
        before = self.row()
        response = self.client.post(self.edit_url, self.payload(title='Must not save', max_responses='0'))
        self.assert_native_field(self.dom(response), value='0', invalid=True)
        self.assertIn('max_responses', response.context['form'].errors)
        self.assertEqual(self.row(), before)

    def test_lowering_cap_below_response_count_is_allowed_and_closes_get_and_post(self):
        Response.objects.bulk_create([Response(survey=self.survey) for _ in range(3)])
        response = self.client.post(self.edit_url, self.payload(max_responses='2'))
        self.assert_builder_redirect(response)
        self.survey.refresh_from_db()
        self.assertEqual(self.survey.max_responses, 2)
        respondent = Client()
        respondent.force_login(self.respondent)
        before_session = dict(respondent.session)
        with patch.object(self.storage, 'save', wraps=self.storage.save) as save:
            for method in ('get', 'post'):
                with self.subTest(method=method):
                    if method == 'get':
                        rejected = respondent.get(self.take_url)
                    else:
                        rejected = respondent.post(self.take_url, {f'question_{self.question.pk}': 'Must not save'})
                    self.assertRedirects(
                        rejected, reverse('surveys:survey_detail', args=[self.survey.pk]),
                        fetch_redirect_response=False,
                    )
        self.assertEqual(Response.objects.filter(survey=self.survey).count(), 3)
        self.assertEqual({key: value for key, value in respondent.session.items() if key.startswith('survey_')}, {
            key: value for key, value in before_session.items() if key.startswith('survey_')
        })
        save.assert_not_called()
        self.mail.assert_not_called()
        self.captcha.assert_not_called()

    def test_removing_cap_reopens_a_full_survey(self):
        Survey.objects.filter(pk=self.survey.pk).update(max_responses=1)
        Response.objects.create(survey=self.survey)
        respondent = Client()
        respondent.force_login(self.respondent)
        self.assertEqual(respondent.get(self.take_url).status_code, 302)
        response = self.client.post(self.edit_url, self.payload(max_responses=''))
        self.assert_builder_redirect(response)
        self.assertEqual(respondent.get(self.take_url).status_code, 200)
        submitted = respondent.post(self.take_url, {f'question_{self.question.pk}': 'Allowed after removal'})
        self.assertEqual(submitted.status_code, 302)
        self.assertEqual(Response.objects.filter(survey=self.survey).count(), 2)

    def test_owner_editor_and_coowner_can_change_the_cap(self):
        for actor in (self.owner, self.editor, self.coowner):
            with self.subTest(actor=actor.username):
                self.client.force_login(actor)
                response = self.client.post(self.edit_url, self.payload(max_responses='12'))
                self.assert_builder_redirect(response)
                self.survey.refresh_from_db()
                self.assertEqual(self.survey.max_responses, 12)
                self.assertEqual(self.client.get(self.builder_url).status_code, 200)

    def test_viewer_and_outsider_cannot_access_edit_or_mutate_settings(self):
        before = self.row()
        for actor in (self.viewer, self.outsider):
            self.client.force_login(actor)
            with self.subTest(actor=actor.username), patch.object(self.storage, 'save', wraps=self.storage.save) as save:
                for method in ('get', 'post'):
                    if method == 'get':
                        response = self.client.get(self.edit_url)
                    else:
                        response = self.client.post(self.edit_url, self.payload(
                            max_responses='3', title='Unauthorized title', header_image=self.upload(),
                        ))
                    self.assertRedirects(
                        response, reverse('surveys:survey_detail', args=[self.survey.pk]),
                        fetch_redirect_response=False,
                    )
                self.assertEqual(self.row(), before)
                save.assert_not_called()

    def test_anonymous_edit_redirects_to_login_without_mutation(self):
        before = self.row()
        for method in ('get', 'post'):
            with self.subTest(method=method):
                response = getattr(Client(), method)(self.edit_url, self.payload(max_responses='3') if method == 'post' else {})
                self.assertEqual(response.status_code, 302)
                self.assertTrue(response.url.startswith(reverse('surveys:login')))
        self.assertEqual(self.row(), before)

    def test_deleted_survey_rejects_both_screens_and_settings_post(self):
        Survey.objects.filter(pk=self.survey.pk).update(is_deleted=True)
        before = self.row()
        for url in (self.edit_url, self.builder_url):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 404)
        with patch.object(self.storage, 'save', wraps=self.storage.save) as save:
            response = self.client.post(self.edit_url, self.payload(max_responses='3', header_image=self.upload()))
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.row(), before)
        save.assert_not_called()

    def test_invalid_edit_rejects_every_setting_and_uploaded_file_without_partial_save(self):
        before = self.row()
        for value in self.invalid_values():
            with self.subTest(value=value), patch.object(self.storage, 'save', wraps=self.storage.save) as save:
                response = self.client.post(self.edit_url, self.payload(
                    title='Must not save', description='Must not save either',
                    max_responses=value, header_image=self.upload(),
                ))
                self.assert_native_field(self.dom(response), value=value, invalid=True)
                form = response.context['form']
                self.assertEqual(set(form.errors), {'max_responses'})
                self.assertEqual(form['title'].value(), 'Must not save')
                self.assertEqual(form['description'].value(), 'Must not save either')
                self.assertEqual(self.row(), before)
                self.assertEqual(list(Path(self.media_root).rglob('*')), [])
                save.assert_not_called()

    def test_invalid_create_does_not_create_survey_membership_or_store_image(self):
        before = Survey.objects.count(), SurveyCollaborator.objects.count()
        for value in self.invalid_values():
            with self.subTest(value=value), patch.object(self.storage, 'save', wraps=self.storage.save) as save:
                response = self.client.post(self.create_url, self.payload(
                    title='Invalid limited survey', max_responses=value, header_image=self.upload(),
                ))
                self.assert_native_field(self.dom(response), value=value, invalid=True)
                self.assertIn('max_responses', response.context['form'].errors)
                self.assertEqual((Survey.objects.count(), SurveyCollaborator.objects.count()), before)
                self.assertEqual(list(Path(self.media_root).rglob('*')), [])
                save.assert_not_called()

    def test_create_blank_and_positive_limits_store_expected_values_and_remain_drafts(self):
        for value, expected in (('', None), ('1', 1), ('25', 25), (str(self.maximum), self.maximum)):
            with self.subTest(value=value):
                title = f'New limit {value or "unlimited"}'
                response = self.client.post(self.create_url, self.payload(title=title, max_responses=value))
                created = Survey.objects.get(title=title)
                self.assert_builder_redirect(response, created.pk)
                self.assertEqual(created.max_responses, expected)
                self.assertFalse(created.is_active)
                self.assertEqual(created.creator, self.owner)

    def test_native_fields_and_help_are_consistent_on_all_get_screens(self):
        for url, expected in ((self.create_url, ''), (self.edit_url, '7'), (self.builder_url, '7')):
            with self.subTest(url=url):
                self.assert_native_field(self.dom(self.client.get(url)), value=expected)

    def test_both_templates_retain_bound_invalid_limit_and_error_text(self):
        form = self.form('-2')
        self.assertFalse(form.is_valid())
        request = RequestFactory().post(self.edit_url)
        request.user = self.owner
        for name, key in (('survey_form.html', 'form'), ('survey_builder.html', 'settings_form')):
            with self.subTest(template=name):
                html = render_to_string(
                    f'surveys/survey_management/{name}',
                    {key: form, 'survey': self.survey, 'questions': [self.question], 'can_edit': True}, request=request,
                )
                dom = _ResponseLimitDOM(html)
                self.assert_native_field(dom, value='-2', invalid=True)
                self.assertIn(str(form.errors['max_responses'][0]), dom.help)

    def test_prefixed_field_help_ids_and_bound_values_match_both_templates(self):
        request = RequestFactory().get(self.edit_url)
        request.user = self.owner
        for bound in (False, True):
            data = {f'limits-{name}': value for name, value in self.payload(max_responses='0').items()} if bound else None
            form = SurveyForm(data, instance=Survey.objects.get(pk=self.survey.pk), prefix='limits')
            if bound:
                self.assertFalse(form.is_valid())
            self.assertEqual(form['max_responses'].help_text, self.help_text)
            for name, key in (('survey_form.html', 'form'), ('survey_builder.html', 'settings_form')):
                with self.subTest(bound=bound, template=name):
                    html = render_to_string(
                        f'surveys/survey_management/{name}',
                        {key: form, 'survey': self.survey, 'questions': [self.question], 'can_edit': True}, request=request,
                    )
                    self.assert_native_field(
                        _ResponseLimitDOM(html), name='limits-max_responses', value='0' if bound else '7', invalid=bound,
                    )

    def test_invalid_submitted_text_is_escaped_in_native_input(self):
        value = '\"><script>LIMIT_XSS</script>'
        response = self.client.post(self.edit_url, self.payload(max_responses=value))
        dom = self.dom(response)
        self.assert_native_field(dom, value=value, invalid=True)
        self.assertFalse(b'<script>LIMIT_XSS</script>' in response.content)
        self.assertEqual(response.context['form']['max_responses'].value(), value)

    def test_get_does_not_write_survey_session_or_files(self):
        before, session = self.row(), dict(self.client.session)
        for url in (self.edit_url, self.builder_url, self.create_url):
            with self.subTest(url=url), CaptureQueriesContext(connection) as queries:
                self.assertEqual(self.client.get(url).status_code, 200)
            writes = [query['sql'] for query in queries if query['sql'].lstrip().upper().startswith(('INSERT ', 'UPDATE ', 'DELETE '))]
            self.assertEqual(writes, [])
        self.assertEqual(self.row(), before)
        self.assertEqual(dict(self.client.session), session)
        self.assertEqual(list(Path(self.media_root).rglob('*')), [])
