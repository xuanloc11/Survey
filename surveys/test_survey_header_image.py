import tempfile
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.template.loader import render_to_string
from django.test import Client, RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import resolve, reverse

from .forms import SurveyForm
from .models import Survey, SurveyCollaborator
from .tokens import make_survey_token, parse_survey_token


class _HeaderImageDOM(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.inputs = []
        self.images = []
        self.links = []
        self.forms = []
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
        elif attrs.get('id', '').endswith('header_image_help'):
            self._help_depth = 1
        if attrs.get('id'):
            self.ids.add(attrs['id'])
        if tag == 'input':
            self.inputs.append(attrs)
        elif tag == 'img':
            self.images.append(attrs)
        elif tag == 'a':
            self.links.append(attrs)
        elif tag == 'form':
            self.forms.append(attrs)
        elif tag == 'label':
            self.labels.append(attrs)

    def handle_endtag(self, tag):
        if self._help_depth:
            self._help_depth -= 1

    def handle_data(self, data):
        if self._help_depth:
            self.help_text.append(data)

    def named(self, name):
        return [attrs for attrs in self.inputs if attrs.get('name') == name]

    @property
    def displayed_urls(self):
        return {attrs.get('src') for attrs in self.images} | {attrs.get('href') for attrs in self.links}


class SurveyHeaderImageTests(TestCase):
    existing_image_help = (
        'Để trống để giữ nguyên ảnh. Chọn ảnh mới để thay hoặc chọn '
        '“Gỡ ảnh hiện tại” để gỡ khỏi khảo sát.'
    )
    new_image_help = 'Chọn một tệp ảnh để làm ảnh tiêu đề (tùy chọn).'

    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.owner = users.create_user('header-image-owner')
        cls.editor = users.create_user('header-image-editor')
        cls.coowner = users.create_user('header-image-coowner')
        cls.viewer = users.create_user('header-image-viewer')
        cls.outsider = users.create_user('header-image-outsider')

    @staticmethod
    def image_bytes(format='PNG', color='red'):
        stream = BytesIO()
        with Image.new('RGB', (3, 2), color) as image:
            image.save(stream, format=format)
        return stream.getvalue()

    def upload(self, name='replacement-header.jpg', *, format='JPEG', color='blue'):
        return SimpleUploadedFile(
            name, self.image_bytes(format, color), content_type=f'image/{format.lower()}',
        )

    def setUp(self):
        self.media_root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=self.media_root))
        self.original_bytes = self.image_bytes()
        self.survey = Survey.objects.create(
            creator=self.owner, title='Survey with header', description='Original description', is_active=True,
            header_image=SimpleUploadedFile('original-header.png', self.original_bytes, content_type='image/png'),
        )
        for user, role in ((self.editor, 'editor'), (self.coowner, 'owner'), (self.viewer, 'viewer')):
            SurveyCollaborator.objects.create(survey=self.survey, user=user, role=role)
        self.original_name = self.survey.header_image.name
        self.original_url = self.survey.header_image.url
        self.original_path = Path(self.survey.header_image.path)
        self.storage = Survey._meta.get_field('header_image').storage
        self.client.force_login(self.owner)
        self.edit_url = reverse('surveys:survey_edit', args=[self.survey.pk])
        self.builder_url = reverse('surveys:survey_detail_token', args=[make_survey_token(self.survey.pk)])
        self.create_url = reverse('surveys:survey_create')

    def settings_payload(self, **changes):
        survey = Survey.objects.get(pk=self.survey.pk)
        data = {
            'title': survey.title, 'description': survey.description, 'password': '',
            'starts_at': '', 'expires_at': '', 'max_responses': '', 'whitelist_emails': '',
        }
        for name in ('is_active', 'allow_review_response', 'send_confirmation_email', 'one_response_only'):
            if getattr(survey, name):
                data[name] = 'on'
        data.update(changes)
        return data

    def row(self):
        return Survey.objects.values().get(pk=self.survey.pk)

    def files(self):
        return {
            path.relative_to(self.media_root).as_posix(): path.read_bytes()
            for path in Path(self.media_root).rglob('*') if path.is_file()
        }

    def dom(self, response):
        self.assertEqual(response.status_code, 200)
        return _HeaderImageDOM(response.content.decode())

    def assert_builder_redirect(self, response, survey_pk=None):
        self.assertEqual(response.status_code, 302)
        destination = resolve(response.url)
        self.assertEqual(destination.view_name, 'surveys:survey_detail_token')
        self.assertEqual(parse_survey_token(destination.kwargs['token']), survey_pk or self.survey.pk)

    def assert_original_retained(self, before=None, file_snapshot=None):
        if before is not None:
            self.assertEqual(self.row(), before)
        self.survey.refresh_from_db()
        self.assertEqual(self.survey.header_image.name, self.original_name)
        self.assertEqual(self.original_path.read_bytes(), self.original_bytes)
        if file_snapshot is not None:
            self.assertEqual(self.files(), file_snapshot)

    def assert_clear_control(self, dom, *, checked=False):
        controls = dom.named('header_image-clear')
        self.assertEqual(len(controls), 1)
        clear = controls[0]
        self.assertEqual(clear.get('type'), 'checkbox')
        self.assertEqual(clear.get('id'), 'header_image-clear_id')
        self.assertEqual('checked' in clear, checked)
        self.assertTrue(any(label.get('for') == clear['id'] for label in dom.labels))

    def assert_file_control(self, dom):
        controls = dom.named('header_image')
        self.assertEqual(len(controls), 1)
        upload = controls[0]
        self.assertEqual(upload.get('type'), 'file')
        self.assertEqual(upload.get('id'), 'id_header_image')
        self.assertEqual(upload.get('accept'), 'image/*')
        self.assertFalse(upload.get('value'))
        self.assertIn('id_header_image_help', (upload.get('aria-describedby') or '').split())
        self.assertIn('id_header_image_help', dom.ids)

    def test_builder_and_standalone_edit_both_offer_the_native_clear_control(self):
        for url in (self.edit_url, self.builder_url):
            with self.subTest(url=url):
                dom = self.dom(self.client.get(url))
                self.assert_clear_control(dom)
                self.assert_file_control(dom)
                self.assertIn(self.original_url, dom.displayed_urls)

    def test_new_and_unprotected_image_forms_have_no_clear_control(self):
        blank = Survey.objects.create(creator=self.owner, title='No image yet')
        urls = (
            self.create_url,
            reverse('surveys:survey_edit', args=[blank.pk]),
            reverse('surveys:survey_detail_token', args=[make_survey_token(blank.pk)]),
        )
        for url in urls:
            with self.subTest(url=url):
                dom = self.dom(self.client.get(url))
                self.assertEqual(dom.named('header_image-clear'), [])
                self.assert_file_control(dom)

    def test_existing_image_help_explains_keep_replace_and_clear_on_both_get_screens(self):
        for url, form_key in ((self.edit_url, 'form'), (self.builder_url, 'settings_form')):
            with self.subTest(url=url):
                response = self.client.get(url)
                dom = self.dom(response)
                field = response.context[form_key]['header_image']
                self.assertEqual(field.help_text, self.existing_image_help)
                self.assertEqual(' '.join(''.join(dom.help_text).split()), self.existing_image_help)

    def test_empty_image_help_only_describes_an_optional_upload(self):
        blank = Survey.objects.create(creator=self.owner, title='Upload-only header help')
        urls = (
            (self.create_url, 'form'),
            (reverse('surveys:survey_edit', args=[blank.pk]), 'form'),
            (reverse('surveys:survey_detail_token', args=[make_survey_token(blank.pk)]), 'settings_form'),
        )
        for url, form_key in urls:
            with self.subTest(url=url):
                response = self.client.get(url)
                dom = self.dom(response)
                self.assertEqual(response.context[form_key]['header_image'].help_text, self.new_image_help)
                self.assertEqual(' '.join(''.join(dom.help_text).split()), self.new_image_help)
                self.assertEqual(dom.named('header_image-clear'), [])

    def test_prefixed_form_keeps_dynamic_bound_help_and_matching_aria_description(self):
        form = SurveyForm(instance=self.survey, prefix='settings')
        field = form['header_image']
        self.assertEqual(field.help_text, self.existing_image_help)
        self.assertEqual(field.help_text, form.fields['header_image'].help_text)
        self.assertEqual(field.auto_id, 'id_settings-header_image')
        help_id = f'{field.auto_id}_help'
        self.assertEqual(field.field.widget.attrs['aria-describedby'], help_id)
        request = RequestFactory().get(self.edit_url)
        request.user = self.owner
        html = render_to_string(
            'surveys/survey_management/survey_form.html',
            {'form': form, 'survey': self.survey, 'title': 'Header image settings'},
            request=request,
        )
        dom = _HeaderImageDOM(html)
        self.assertEqual(dom.named('settings-header_image')[0]['aria-describedby'], help_id)
        self.assertIn(help_id, dom.ids)
        self.assertEqual(' '.join(''.join(dom.help_text).split()), self.existing_image_help)
        self.assertEqual(dom.named('settings-header_image-clear')[0]['id'], 'settings-header_image-clear_id')

    def test_both_edit_screens_post_multipart_data_to_the_edit_endpoint(self):
        for url in (self.edit_url, self.builder_url):
            with self.subTest(url=url):
                dom = self.dom(self.client.get(url))
                self.assertTrue(any(
                    form.get('method', '').lower() == 'post'
                    and form.get('enctype') == 'multipart/form-data'
                    and form.get('action', self.edit_url) in ('', self.edit_url)
                    for form in dom.forms
                ))

    def test_empty_upload_keeps_exact_existing_filename_and_file_bytes(self):
        files = self.files()
        with patch.object(self.storage, 'save', wraps=self.storage.save) as save:
            response = self.client.post(self.edit_url, self.settings_payload(title='Renamed survey'))
        self.assert_builder_redirect(response)
        save.assert_not_called()
        self.assert_original_retained(file_snapshot=files)
        self.assertEqual(self.survey.title, 'Renamed survey')

    def test_unchecked_clear_control_keeps_image(self):
        with patch.object(self.storage, 'save', wraps=self.storage.save) as save:
            response = self.client.post(self.edit_url, self.settings_payload(**{'header_image-clear': ''}))
        self.assert_builder_redirect(response)
        save.assert_not_called()
        self.assert_original_retained()

    def test_valid_replacement_saves_actual_image_and_updates_both_displays(self):
        replacement_bytes = self.image_bytes('JPEG', 'blue')
        with patch.object(self.storage, 'save', wraps=self.storage.save) as save:
            response = self.client.post(self.edit_url, self.settings_payload(
                title='Replaced header', header_image=self.upload(),
            ))
        self.assert_builder_redirect(response)
        self.assertEqual(save.call_count, 1)
        self.survey.refresh_from_db()
        self.assertNotEqual(self.survey.header_image.name, self.original_name)
        self.assertEqual(Path(self.survey.header_image.path).read_bytes(), replacement_bytes)
        self.assertEqual(self.original_path.read_bytes(), self.original_bytes)
        for url in (self.edit_url, self.builder_url):
            with self.subTest(url=url):
                dom = self.dom(self.client.get(url))
                self.assertIn(self.survey.header_image.url, dom.displayed_urls)
                self.assertNotIn(self.original_url, dom.displayed_urls)
                self.assert_clear_control(dom)

    def test_replacing_with_same_filename_keeps_the_old_file_unchanged(self):
        replacement = self.upload('original-header.png', format='PNG', color='green')
        response = self.client.post(self.edit_url, self.settings_payload(header_image=replacement))
        self.assert_builder_redirect(response)
        self.survey.refresh_from_db()
        self.assertNotEqual(self.survey.header_image.name, self.original_name)
        self.assertEqual(Path(self.survey.header_image.path).read_bytes(), self.image_bytes('PNG', 'green'))
        self.assertEqual(self.original_path.read_bytes(), self.original_bytes)

    def test_owner_can_explicitly_clear_the_image_reference(self):
        with patch.object(self.storage, 'save', wraps=self.storage.save) as save:
            response = self.client.post(self.edit_url, self.settings_payload(**{'header_image-clear': 'on'}))
        self.assert_builder_redirect(response)
        self.survey.refresh_from_db()
        self.assertFalse(self.survey.header_image)
        save.assert_not_called()
        for url in (self.edit_url, self.builder_url):
            with self.subTest(url=url):
                dom = self.dom(self.client.get(url))
                self.assertEqual(dom.named('header_image-clear'), [])
                self.assertNotIn(self.original_url, dom.displayed_urls)

    def test_editor_and_coowner_can_clear_the_image_reference(self):
        for actor in (self.editor, self.coowner):
            with self.subTest(actor=actor.username):
                Survey.objects.filter(pk=self.survey.pk).update(header_image=self.original_name)
                manager = Client()
                manager.force_login(actor)
                with patch.object(self.storage, 'save', wraps=self.storage.save) as save:
                    response = manager.post(self.edit_url, self.settings_payload(**{'header_image-clear': 'on'}))
                self.assert_builder_redirect(response)
                self.survey.refresh_from_db()
                self.assertFalse(self.survey.header_image)
                save.assert_not_called()

    def test_viewer_and_outsider_cannot_clear_or_replace_an_image(self):
        before, files = self.row(), self.files()
        for actor in (self.viewer, self.outsider):
            manager = Client()
            manager.force_login(actor)
            for replace in (False, True):
                with self.subTest(actor=actor.username, replace=replace):
                    data = self.settings_payload(title='Unauthorized change', **{'header_image-clear': 'on'})
                    if replace:
                        data['header_image'] = self.upload()
                    with patch.object(self.storage, 'save', wraps=self.storage.save) as save:
                        response = manager.post(self.edit_url, data)
                    self.assertRedirects(
                        response, reverse('surveys:survey_detail', args=[self.survey.pk]),
                        fetch_redirect_response=False,
                    )
                    save.assert_not_called()
                    self.assert_original_retained(before, files)

    def test_unauthenticated_edit_redirects_without_saving_uploaded_image(self):
        before, files = self.row(), self.files()
        with patch.object(self.storage, 'save', wraps=self.storage.save) as save:
            response = Client().post(self.edit_url, self.settings_payload(header_image=self.upload()))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.startswith(reverse('surveys:login')))
        save.assert_not_called()
        self.assert_original_retained(before, files)

    def test_invalid_image_rejects_all_changes_without_storage_write(self):
        before, files = self.row(), self.files()
        data = self.settings_payload(
            title='Must not save', description='Must not save either', max_responses='5',
            header_image=SimpleUploadedFile('invalid.png', b'not-an-image', content_type='image/png'),
        )
        with patch.object(self.storage, 'save', wraps=self.storage.save) as save:
            response = self.client.post(self.edit_url, data)
        dom = self.dom(response)
        form = response.context['form']
        self.assertTrue(form.is_bound)
        self.assertEqual(form.errors.as_data()['header_image'][0].code, 'invalid_image')
        self.assertEqual(form['title'].value(), 'Must not save')
        self.assertEqual(form['description'].value(), 'Must not save either')
        self.assertIn(self.original_url, dom.displayed_urls)
        save.assert_not_called()
        self.assert_original_retained(before, files)

    def test_valid_image_with_disallowed_filename_extension_is_rejected(self):
        before, files = self.row(), self.files()
        with patch.object(self.storage, 'save', wraps=self.storage.save) as save:
            response = self.client.post(self.edit_url, self.settings_payload(
                title='Must not save', header_image=self.upload('disallowed.txt', format='PNG'),
            ))
        self.assertEqual(response.status_code, 200)
        self.assertIn('header_image', response.context['form'].errors)
        save.assert_not_called()
        self.assert_original_retained(before, files)

    def test_clear_and_upload_contradiction_rejects_entire_form_and_retains_clear_intent(self):
        before, files = self.row(), self.files()
        data = self.settings_payload(
            title='Must not save', description='Changed description', header_image=self.upload(),
            **{'header_image-clear': 'on'},
        )
        with patch.object(self.storage, 'save', wraps=self.storage.save) as save:
            response = self.client.post(self.edit_url, data)
        dom = self.dom(response)
        self.assertEqual(response.context['form'].errors.as_data()['header_image'][0].code, 'contradiction')
        self.assert_clear_control(dom, checked=True)
        self.assertIn(self.original_url, dom.displayed_urls)
        save.assert_not_called()
        self.assert_original_retained(before, files)

    def test_invalid_other_field_does_not_clear_image_and_checkbox_stays_checked(self):
        before, files = self.row(), self.files()
        with patch.object(self.storage, 'save', wraps=self.storage.save) as save:
            response = self.client.post(self.edit_url, self.settings_payload(title='', **{'header_image-clear': 'on'}))
        dom = self.dom(response)
        self.assertIn('title', response.context['form'].errors)
        self.assert_clear_control(dom, checked=True)
        self.assert_file_control(dom)
        self.assertIn(self.original_url, dom.displayed_urls)
        save.assert_not_called()
        self.assert_original_retained(before, files)

    def test_valid_upload_with_other_field_error_keeps_old_image_and_requests_reselection(self):
        before, files = self.row(), self.files()
        with patch.object(self.storage, 'save', wraps=self.storage.save) as save:
            response = self.client.post(self.edit_url, self.settings_payload(
                max_responses='not-a-number', header_image=self.upload(),
            ))
        dom = self.dom(response)
        form = response.context['form']
        self.assertIn('max_responses', form.errors)
        self.assertNotIn('header_image', form.errors)
        self.assertIn('header_image', form.cleaned_data)
        self.assertIn(self.original_url, dom.displayed_urls)
        self.assert_file_control(dom)
        self.assertIn('chọn lại', response.content.decode().lower())
        save.assert_not_called()
        self.assert_original_retained(before, files)

    def test_fixing_other_field_and_retrying_the_checked_clear_succeeds(self):
        first = self.client.post(self.edit_url, self.settings_payload(title='', **{'header_image-clear': 'on'}))
        self.assertEqual(first.status_code, 200)
        self.assert_original_retained()
        second = self.client.post(self.edit_url, self.settings_payload(title='Fixed title', **{'header_image-clear': 'on'}))
        self.assert_builder_redirect(second)
        self.survey.refresh_from_db()
        self.assertEqual(self.survey.title, 'Fixed title')
        self.assertFalse(self.survey.header_image)

    def test_retry_after_invalid_image_can_save_a_valid_replacement(self):
        first = self.client.post(self.edit_url, self.settings_payload(
            header_image=SimpleUploadedFile('invalid.jpg', b'bad', content_type='image/jpeg'),
        ))
        self.assertEqual(first.status_code, 200)
        self.assert_original_retained()
        second = self.client.post(self.edit_url, self.settings_payload(header_image=self.upload()))
        self.assert_builder_redirect(second)
        self.survey.refresh_from_db()
        self.assertEqual(Path(self.survey.header_image.path).read_bytes(), self.image_bytes('JPEG', 'blue'))

    def test_create_accepts_valid_image_but_always_starts_as_draft(self):
        data = self.settings_payload(title='New survey with image', header_image=self.upload())
        response = self.client.post(self.create_url, data)
        created = Survey.objects.get(title='New survey with image')
        self.assert_builder_redirect(response, created.pk)
        self.assertEqual(created.creator, self.owner)
        self.assertFalse(created.is_active)
        self.assertEqual(Path(created.header_image.path).read_bytes(), self.image_bytes('JPEG', 'blue'))
        dom = self.dom(self.client.get(response.url))
        self.assertIn(created.header_image.url, dom.displayed_urls)
        self.assert_clear_control(dom)

    def test_create_invalid_image_has_bound_error_and_creates_no_survey_or_file(self):
        count, files = Survey.objects.count(), self.files()
        with patch.object(self.storage, 'save', wraps=self.storage.save) as save:
            response = self.client.post(self.create_url, self.settings_payload(
                title='Invalid new survey', header_image=SimpleUploadedFile('bad.png', b'bad', content_type='image/png'),
            ))
        dom = self.dom(response)
        self.assertIn('header_image', response.context['form'].errors)
        self.assertEqual(response.context['form']['title'].value(), 'Invalid new survey')
        self.assertEqual(dom.named('header_image-clear'), [])
        self.assertEqual(Survey.objects.count(), count)
        self.assertEqual(self.files(), files)
        save.assert_not_called()

    def test_create_valid_upload_with_invalid_title_is_not_saved(self):
        count, files = Survey.objects.count(), self.files()
        with patch.object(self.storage, 'save', wraps=self.storage.save) as save:
            response = self.client.post(self.create_url, self.settings_payload(title='', header_image=self.upload()))
        dom = self.dom(response)
        self.assertIn('title', response.context['form'].errors)
        self.assertNotIn('header_image', response.context['form'].errors)
        self.assertIn('chọn lại', response.content.decode().lower())
        self.assertEqual(dom.named('header_image-clear'), [])
        self.assertEqual(Survey.objects.count(), count)
        self.assertEqual(self.files(), files)
        save.assert_not_called()

    def test_deleted_survey_blocks_builder_and_edit_upload_or_clear(self):
        Survey.objects.filter(pk=self.survey.pk).update(is_deleted=True)
        before, files = self.row(), self.files()
        with patch.object(self.storage, 'save', wraps=self.storage.save) as save:
            for url in (self.edit_url, self.builder_url):
                with self.subTest(url=url):
                    self.assertEqual(self.client.get(url).status_code, 404)
            for replace in (False, True):
                data = self.settings_payload(**{'header_image-clear': 'on'})
                if replace:
                    data['header_image'] = self.upload()
                with self.subTest(replace=replace):
                    self.assertEqual(self.client.post(self.edit_url, data).status_code, 404)
        save.assert_not_called()
        self.assert_original_retained(before, files)

    def test_get_does_not_mutate_database_session_or_files(self):
        before, files, session = self.row(), self.files(), dict(self.client.session)
        for url in (self.edit_url, self.builder_url, self.create_url):
            with self.subTest(url=url), CaptureQueriesContext(connection) as queries:
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
            writes = [query['sql'] for query in queries if query['sql'].lstrip().upper().startswith(('INSERT ', 'UPDATE ', 'DELETE '))]
            self.assertEqual(writes, [])
        self.assertEqual(dict(self.client.session), session)
        self.assert_original_retained(before, files)

    def test_form_cleaned_values_distinguish_keep_replace_and_clear_without_saving(self):
        files = self.files()
        keep = SurveyForm(self.settings_payload(), instance=Survey.objects.get(pk=self.survey.pk))
        self.assertTrue(keep.is_valid(), keep.errors.as_text())
        self.assertEqual(keep.cleaned_data['header_image'].name, self.original_name)
        clear = SurveyForm(self.settings_payload(**{'header_image-clear': 'on'}), instance=Survey.objects.get(pk=self.survey.pk))
        self.assertTrue(clear.is_valid(), clear.errors.as_text())
        self.assertIs(clear.cleaned_data['header_image'], False)
        replace = SurveyForm(
            self.settings_payload(), files={'header_image': self.upload()},
            instance=Survey.objects.get(pk=self.survey.pk),
        )
        self.assertTrue(replace.is_valid(), replace.errors.as_text())
        self.assertEqual(replace.cleaned_data['header_image'].read(), self.image_bytes('JPEG', 'blue'))
        self.assert_original_retained(file_snapshot=files)
