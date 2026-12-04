from html.parser import HTMLParser
from io import BytesIO
from unittest.mock import patch

from openpyxl import load_workbook

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import resolve, reverse

from .forms import SurveyForm
from .models import Question, Response, ResponseAttachment, Survey, SurveyCollaborator
from .tokens import make_survey_token, parse_survey_token


class _WhitelistTextarea(HTMLParser):
    def __init__(self):
        super().__init__()
        self.attributes = None
        self.value = ''
        self.in_whitelist = False

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == 'textarea' and attributes.get('name') == 'whitelist_emails':
            self.attributes = attributes
            self.in_whitelist = True

    def handle_data(self, data):
        if self.in_whitelist:
            self.value += data

    def handle_endtag(self, tag):
        if tag == 'textarea' and self.in_whitelist:
            # Browsers discard the first newline after a textarea start tag.
            if self.value.startswith('\r\n'):
                self.value = self.value[2:]
            elif self.value.startswith('\n'):
                self.value = self.value[1:]
            self.in_whitelist = False


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class SurveyWhitelistTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.owner = users.create_user('whitelist-owner', email='owner@example.com')
        cls.editor = users.create_user('whitelist-editor', email='editor@example.com')
        cls.viewer = users.create_user('whitelist-viewer', email='viewer@example.com')
        cls.allowed = users.create_user('whitelist-allowed', email='allowed@example.com')
        cls.outsider = users.create_user('whitelist-outsider', email='outsider@example.com')
        cls.survey = Survey.objects.create(
            creator=cls.owner, title='Whitelist test survey', description='Original description',
            is_active=True, one_response_only=False, allow_review_response=False,
            send_confirmation_email=True, whitelist_emails='allowed@example.com',
        )
        SurveyCollaborator.objects.create(survey=cls.survey, user=cls.editor, role='editor')
        SurveyCollaborator.objects.create(survey=cls.survey, user=cls.viewer, role='viewer')
        cls.question = Question.objects.create(
            survey=cls.survey, text='PRIVATE_WHITELIST_QUESTION', question_type='text', order=1,
        )
        cls.upload = Question.objects.create(
            survey=cls.survey, text='Optional upload', question_type='upload', order=2, is_required=False,
        )

    def setUp(self):
        self.edit_url = reverse('surveys:survey_edit', args=[self.survey.pk])
        self.builder_url = reverse('surveys:survey_detail_token', args=[make_survey_token(self.survey.pk)])
        self.take_url = reverse('surveys:survey_take', args=[self.survey.pk])
        self.captcha = self.enterContext(patch('surveys.views.take.requests.post'))
        self.captcha.return_value.json.return_value = {'success': True}
        self.mail = self.enterContext(patch('surveys.views.take.send_mail', return_value=1))
        self.storage_save = self.enterContext(patch(
            'django.core.files.storage.FileSystemStorage.save',
            side_effect=AssertionError('Whitelist tests must not write uploaded files'),
        ))

    def payload(self, **changes):
        return {
            'title': 'Updated whitelist survey', 'description': 'Updated description',
            'is_active': 'on', 'starts_at': '', 'expires_at': '', 'max_responses': '',
            'password': '', 'whitelist_emails': 'allowed@example.com',
            'send_confirmation_email': 'on', **changes,
        }

    def form(self, raw, *, instance=None):
        return SurveyForm(self.payload(whitelist_emails=raw), instance=instance)

    def assert_invalid_whitelist(self, form):
        self.assertFalse(form.is_valid())
        self.assertIn('whitelist_emails', form.errors)
        errors = form.errors.as_data()['whitelist_emails']
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0].code, 'invalid_whitelist')
        return errors[0]

    def assert_builder_redirect(self, response, survey_pk=None):
        self.assertEqual(response.status_code, 302)
        destination = resolve(response.url)
        self.assertEqual(destination.view_name, 'surveys:survey_detail_token')
        self.assertEqual(parse_survey_token(destination.kwargs['token']), survey_pk or self.survey.pk)

    def participation_markers(self):
        return {
            key: value for key, value in self.client.session.items()
            if key.startswith(('survey_done_', 'survey_response_', 'survey_confirmation_email_'))
        }

    def assert_no_submission_effects(self, expected_responses=0):
        self.assertEqual(Response.objects.count(), expected_responses)
        self.assertEqual(ResponseAttachment.objects.count(), 0)
        self.storage_save.assert_not_called()
        self.captcha.assert_not_called()
        self.mail.assert_not_called()

    def test_new_survey_rejects_an_invalid_whitelist_email(self):
        form = SurveyForm({'title': 'Whitelist validation', 'whitelist_emails': 'not-an-email'})
        self.assert_invalid_whitelist(form)

    def test_invalid_first_and_middle_lines_are_reported_without_echoing_input(self):
        for raw, line in (
            ('private-invalid-entry\nvalid@example.com', 1),
            ('valid@example.com\nprivate-invalid-entry\nanother@example.com', 2),
        ):
            with self.subTest(line=line):
                form = self.form(raw)
                error = self.assert_invalid_whitelist(form)
                self.assertEqual(error.params['lines'], str(line))
                self.assertNotIn('private-invalid-entry', str(form.errors['whitelist_emails']))
                self.assertNotIn('valid@example.com', str(form.errors['whitelist_emails']))

    def test_comma_semicolon_and_display_name_lists_are_not_single_email_lines(self):
        for raw in (
            'one@example.com,two@example.com',
            'one@example.com;two@example.com',
            'A Person <one@example.com>',
        ):
            with self.subTest(raw=raw):
                self.assert_invalid_whitelist(self.form(raw))

    def test_leading_blank_lines_keep_original_line_numbers_including_crlf(self):
        for newline in ('\n', '\r\n'):
            with self.subTest(newline=repr(newline)):
                raw = newline.join(('', '  ', 'bad-private-first', 'valid@example.com', 'bad-private-second'))
                form = self.form(raw)
                error = self.assert_invalid_whitelist(form)
                self.assertEqual(error.params['lines'], '3, 5')
                self.assertEqual(form['whitelist_emails'].value(), raw)

    def test_many_errors_show_first_five_line_numbers_and_a_bounded_remaining_count(self):
        raw = '\n' * 100 + '\n'.join(f'private-invalid-entry-{index}' for index in range(12))
        form = self.form(raw)
        error = self.assert_invalid_whitelist(form)
        self.assertEqual(error.params['lines'], '101, 102, 103, 104, 105')
        message = str(form.errors['whitelist_emails'])
        self.assertRegex(message, r'\b7\b')
        for line in range(106, 113):
            self.assertNotRegex(message, rf'\b{line}\b')
        self.assertNotIn('private-invalid-entry', message)
        self.assertLess(len(message), 300)

    def test_normalization_trims_lowercases_and_deduplicates_in_first_seen_order(self):
        form = self.form('  SECOND@Example.COM  \nfirst@example.com\nSECOND@example.com\n First@EXAMPLE.COM ')
        self.assertTrue(form.is_valid(), form.errors.as_json())
        self.assertEqual(form.cleaned_data['whitelist_emails'], 'second@example.com\nfirst@example.com')

    def test_blank_lines_and_crlf_are_normalized_in_new_lists(self):
        form = self.form('\r\n  \r\n FIRST@Example.com \r\n\r\nsecond@example.com\r\n\t\r\n')
        self.assertTrue(form.is_valid(), form.errors.as_json())
        self.assertEqual(form.cleaned_data['whitelist_emails'], 'first@example.com\nsecond@example.com')

    def test_new_empty_lists_clean_to_an_empty_string(self):
        for raw in ('', '  ', '\n\r\n \t\n'):
            with self.subTest(raw=repr(raw)):
                form = self.form(raw)
                self.assertTrue(form.is_valid(), form.errors.as_json())
                self.assertEqual(form.cleaned_data['whitelist_emails'], '')

    def test_unicode_domains_and_punycode_remain_distinct_without_nfkc_or_casefold(self):
        raw = (
            'USER@BÜCHER.DE\nuser@xn--bcher-kva.de\n'
            'USER@ｅxample.com\nuser@example.com\nUser@Straße.de\nUSER@STRASSE.DE'
        )
        form = self.form(raw)
        self.assertTrue(form.is_valid(), form.errors.as_json())
        self.assertEqual(form.cleaned_data['whitelist_emails'].splitlines(), [
            'user@bücher.de', 'user@xn--bcher-kva.de', 'user@ｅxample.com',
            'user@example.com', 'user@straße.de', 'user@strasse.de',
        ])

    def test_unicode_local_parts_are_rejected_instead_of_being_normalized(self):
        for raw in ('người@example.com', 'üser@example.com', 'ｕser@example.com'):
            with self.subTest(raw=raw):
                self.assert_invalid_whitelist(self.form(raw))

    def test_email_length_matches_the_user_email_field_boundary(self):
        max_length = get_user_model()._meta.get_field('email').max_length
        self.assertEqual(max_length, 254)
        email = 'a' * 64 + '@' + 'b' * 63 + '.' + 'c' * 63 + '.' + 'd' * 61
        self.assertEqual(len(email), max_length)
        valid = self.form(email)
        self.assertTrue(valid.is_valid(), valid.errors.as_json())
        self.assertEqual(valid.cleaned_data['whitelist_emails'], email)
        self.assert_invalid_whitelist(self.form(email + 'd'))

    def test_unchanged_invalid_legacy_list_is_preserved_exactly_on_unrelated_edit(self):
        legacy = '\r\nprivate-invalid-legacy\r\n UPPER@EXAMPLE.COM \r\nother invalid legacy\r\n'
        Survey.objects.filter(pk=self.survey.pk).update(whitelist_emails=legacy)
        for raw in (
            legacy, legacy.replace('\r\n', '\n'), legacy.replace('\r\n', '\r'),
            legacy.strip(), '\n\n' + legacy + '\n  \n',
        ):
            with self.subTest(raw=repr(raw)):
                form = self.form(raw, instance=Survey.objects.get(pk=self.survey.pk))
                self.assertTrue(form.is_valid(), form.errors.as_json())
                self.assertEqual(form.cleaned_data['whitelist_emails'], legacy)
                saved = form.save()
                saved.refresh_from_db()
                self.assertEqual(saved.whitelist_emails, legacy)
                self.assertEqual(saved.title, 'Updated whitelist survey')

    def test_legacy_comparison_does_not_treat_unicode_separators_as_browser_newlines(self):
        for separator in ('\v', '\f', '\x85', '\u2028', '\u2029'):
            with self.subTest(separator=repr(separator)):
                legacy = f'invalid{separator}UPPER@example.com'
                Survey.objects.filter(pk=self.survey.pk).update(whitelist_emails=legacy)
                unchanged = self.form(legacy, instance=Survey.objects.get(pk=self.survey.pk))
                self.assertTrue(unchanged.is_valid(), unchanged.errors.as_json())
                self.assertEqual(unchanged.cleaned_data['whitelist_emails'], legacy)
                changed = self.form(
                    'invalid\nUPPER@example.com', instance=Survey.objects.get(pk=self.survey.pk),
                )
                self.assert_invalid_whitelist(changed)
                self.assertEqual(changed['whitelist_emails'].value(), 'invalid\nUPPER@example.com')
                self.assertEqual(Survey.objects.get(pk=self.survey.pk).whitelist_emails, legacy)

    def test_null_character_uses_bounded_line_diagnostics_and_preserves_raw_input(self):
        raw = '\n\nbad\x00value\nanother-invalid'
        form = self.form(raw)
        error = self.assert_invalid_whitelist(form)
        self.assertEqual(error.params['lines'], '3, 4')
        self.assertEqual(form['whitelist_emails'].value(), raw)
        self.assertNotIn('whitelist_emails', form.cleaned_data)
        message = str(form.errors['whitelist_emails'])
        self.assertNotIn('bad', message)
        self.assertNotIn('another-invalid', message)
        self.assertNotIn('\x00', message)

    def test_modified_invalid_legacy_content_is_validated(self):
        legacy = 'not-a-valid-email\nvalid@example.com'
        Survey.objects.filter(pk=self.survey.pk).update(whitelist_emails=legacy)
        for raw in ('different-invalid-email\nvalid@example.com', 'not-a-valid-email\nother@example.com'):
            with self.subTest(raw=raw):
                form = self.form(raw, instance=Survey.objects.get(pk=self.survey.pk))
                self.assert_invalid_whitelist(form)
        self.assertEqual(Survey.objects.get(pk=self.survey.pk).whitelist_emails, legacy)

    def test_legacy_exception_does_not_ignore_changes_inside_lines(self):
        legacy = 'not-a-valid-email\n  valid@example.com  \nother invalid'
        Survey.objects.filter(pk=self.survey.pk).update(whitelist_emails=legacy)
        form = self.form(
            legacy.replace('  valid@example.com  ', 'valid@example.com'),
            instance=Survey.objects.get(pk=self.survey.pk),
        )
        self.assert_invalid_whitelist(form)

    def test_invalid_legacy_list_can_be_cleared_or_replaced_with_valid_normalized_values(self):
        for raw, expected in (('', ''), ('\n \n', ''), (' FIXED@EXAMPLE.COM \nfixed@example.com', 'fixed@example.com')):
            with self.subTest(raw=repr(raw)):
                Survey.objects.filter(pk=self.survey.pk).update(whitelist_emails='invalid legacy')
                form = self.form(raw, instance=Survey.objects.get(pk=self.survey.pk))
                self.assertTrue(form.is_valid(), form.errors.as_json())
                saved = form.save()
                saved.refresh_from_db()
                self.assertEqual(saved.whitelist_emails, expected)

    def test_an_unsaved_instance_with_manual_pk_has_no_legacy_exception(self):
        legacy = 'invalid legacy'
        instance = Survey(pk=self.survey.pk, creator=self.owner, title='Unsaved', whitelist_emails=legacy)
        self.assertTrue(instance._state.adding)
        self.assert_invalid_whitelist(self.form(legacy, instance=instance))

    def test_owner_and_editor_save_normalized_new_whitelists(self):
        for actor in (self.owner, self.editor):
            with self.subTest(actor=actor.username):
                self.client.force_login(actor)
                raw = ' SECOND@EXAMPLE.COM \r\n\r\n FIRST@example.com \r\nsecond@example.com'
                response = self.client.post(self.edit_url, self.payload(whitelist_emails=raw))
                self.assert_builder_redirect(response)
                saved = Survey.objects.get(pk=self.survey.pk)
                self.assertEqual(saved.whitelist_emails, 'second@example.com\nfirst@example.com')
                self.assertEqual(saved.title, 'Updated whitelist survey')

    def test_invalid_edit_is_bound_retains_raw_text_and_does_not_partially_save(self):
        self.client.force_login(self.owner)
        before = Survey.objects.values().get(pk=self.survey.pk)
        raw = '\r\n  \r\n<script>private-invalid</script>\r\nVALID@EXAMPLE.COM\r\n'
        response = self.client.post(self.edit_url, self.payload(
            title='Must not save', description='Must not save either',
            whitelist_emails=raw, password='must-not-be-hashed', is_active='',
        ))
        self.assertEqual(response.status_code, 200)
        form = response.context['form']
        self.assertTrue(form.is_bound)
        error = self.assert_invalid_whitelist(form)
        self.assertEqual(error.params['lines'], '3')
        self.assertEqual(form['whitelist_emails'].value(), raw)
        self.assertEqual(form['title'].value(), 'Must not save')
        parser = _WhitelistTextarea()
        parser.feed(response.content.decode())
        self.assertIsNotNone(parser.attributes)
        self.assertEqual(parser.value.replace('\r\n', '\n'), raw.replace('\r\n', '\n'))
        self.assertNotContains(response, '<script>private-invalid</script>')
        self.assertNotIn('private-invalid', str(form.errors['whitelist_emails']))
        self.assertEqual(Survey.objects.values().get(pk=self.survey.pk), before)
        self.assert_no_submission_effects()

    def test_invalid_create_does_not_create_a_survey_or_collaborator(self):
        self.client.force_login(self.owner)
        survey_count = Survey.objects.count()
        collaborators = list(SurveyCollaborator.objects.order_by('pk').values())
        response = self.client.post(reverse('surveys:survey_create'), self.payload(
            title='Rejected new survey', whitelist_emails='valid@example.com\nprivate invalid email',
        ))
        self.assertEqual(response.status_code, 200)
        self.assert_invalid_whitelist(response.context['form'])
        self.assertEqual(Survey.objects.count(), survey_count)
        self.assertEqual(list(SurveyCollaborator.objects.order_by('pk').values()), collaborators)

    def test_create_view_saves_only_normalized_whitelist_values(self):
        self.client.force_login(self.owner)
        response = self.client.post(reverse('surveys:survey_create'), self.payload(
            title='New valid whitelist', whitelist_emails=' A@EXAMPLE.COM \n\na@example.com\nb@example.com ',
        ))
        saved = Survey.objects.get(title='New valid whitelist')
        self.assert_builder_redirect(response, saved.pk)
        self.assertEqual(saved.whitelist_emails, 'a@example.com\nb@example.com')
        self.assertFalse(saved.is_active)

    def test_unrelated_edit_view_preserves_invalid_legacy_bytes(self):
        legacy = '\r\nold invalid list\r\n UPPER@EXAMPLE.COM \r\n'
        Survey.objects.filter(pk=self.survey.pk).update(whitelist_emails=legacy)
        self.client.force_login(self.owner)
        response = self.client.post(self.edit_url, self.payload(whitelist_emails=legacy.replace('\r\n', '\n').strip()))
        self.assert_builder_redirect(response)
        saved = Survey.objects.get(pk=self.survey.pk)
        self.assertEqual(saved.whitelist_emails, legacy)
        self.assertEqual(saved.title, 'Updated whitelist survey')

    def test_settings_and_builder_use_shared_native_field_and_participation_only_help(self):
        self.client.force_login(self.owner)
        help_text = SurveyForm().fields['whitelist_emails'].help_text
        self.assertTrue(help_text)
        self.assertIn('tham gia', help_text.lower())
        self.assertIn('không', help_text.lower())
        self.assertIn('kết quả', help_text.lower())
        self.assertTrue('xuất' in help_text.lower() or 'export' in help_text.lower())
        model_help = Survey._meta.get_field('whitelist_emails').help_text
        self.assertIn('không', model_help.lower())
        self.assertNotIn('tham gia/export', model_help)
        for url, context_name in (
            (reverse('surveys:survey_create'), 'form'), (self.edit_url, 'form'),
            (self.builder_url, 'settings_form'),
        ):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                field = response.context[context_name]['whitelist_emails']
                self.assertEqual(field.help_text, help_text)
                self.assertContains(response, help_text)
                parser = _WhitelistTextarea()
                parser.feed(response.content.decode())
                self.assertIsNotNone(parser.attributes)
                expected = '' if context_name == 'form' and url == reverse('surveys:survey_create') else 'allowed@example.com'
                self.assertEqual(parser.value, expected)

    def test_anonymous_entry_redirects_to_login_before_any_submission_effect(self):
        before = self.participation_markers()
        for method in ('get', 'post'):
            with self.subTest(method=method):
                response = getattr(self.client, method)(self.take_url, {
                    f'question_{self.question.pk}': 'Must not save', 'cf-turnstile-response': 'token',
                } if method == 'post' else {})
                self.assertEqual(response.status_code, 302)
                self.assertTrue(response.url.startswith(reverse('surveys:login') + '?next='))
                self.assertEqual(self.participation_markers(), before)
                self.assert_no_submission_effects()

    def test_user_email_case_and_outer_whitespace_match_normalized_whitelist(self):
        get_user_model().objects.filter(pk=self.allowed.pk).update(email='  ALLOWED@Example.COM  ')
        self.allowed.refresh_from_db()
        self.client.force_login(self.allowed)
        response = self.client.get(self.take_url)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context['need_password'])
        self.assertContains(response, self.question.text)
        self.assert_no_submission_effects()

    def test_whitelisted_user_can_submit_but_does_not_become_a_collaborator(self):
        self.client.force_login(self.allowed)
        response = self.client.post(self.take_url, {f'question_{self.question.pk}': 'Allowed response'})
        self.assertRedirects(
            response, reverse('surveys:survey_thankyou', args=[self.survey.pk]), fetch_redirect_response=False,
        )
        saved = Response.objects.get(survey=self.survey)
        self.assertEqual(saved.respondent, self.allowed)
        self.assertEqual(saved.response_data, {str(self.question.pk): 'Allowed response'})
        self.assertFalse(SurveyCollaborator.objects.filter(survey=self.survey, user=self.allowed).exists())
        self.mail.assert_called_once()
        self.captcha.assert_not_called()

    def test_outside_email_is_denied_on_get_and_post_without_db_file_email_or_captcha_effects(self):
        self.client.force_login(self.outsider)
        before = self.participation_markers()
        for method in ('get', 'post'):
            with self.subTest(method=method):
                response = (
                    self.client.get(self.take_url) if method == 'get'
                    else self.client.post(self.take_url, {
                        f'question_{self.question.pk}': 'Must not save',
                        f'question_{self.upload.pk}': SimpleUploadedFile('private.png', b'data', content_type='image/png'),
                        'cf-turnstile-response': 'token',
                    })
                )
                self.assertRedirects(
                    response, reverse('surveys:survey_detail', args=[self.survey.pk]), fetch_redirect_response=False,
                )
                self.assertEqual(self.participation_markers(), before)
                self.assert_no_submission_effects()

    def test_whitelist_membership_does_not_grant_results_or_either_export(self):
        Response.objects.create(survey=self.survey, response_data={str(self.question.pk): 'PRIVATE_RESULT_VALUE'})
        self.client.force_login(self.allowed)
        for endpoint in ('survey_results', 'survey_export_csv', 'survey_export_excel'):
            with self.subTest(endpoint=endpoint):
                response = self.client.get(reverse(f'surveys:{endpoint}', args=[self.survey.pk]))
                self.assertEqual(response.status_code, 404)
                self.assertNotContains(response, 'PRIVATE_RESULT_VALUE', status_code=404)
        self.assert_no_submission_effects(expected_responses=1)

    def test_viewer_outside_whitelist_can_still_view_results_and_export(self):
        Response.objects.create(survey=self.survey, response_data={str(self.question.pk): 'PRIVATE_RESULT_VALUE'})
        self.client.force_login(self.viewer)
        denied_take = self.client.get(self.take_url)
        self.assertRedirects(
            denied_take, reverse('surveys:survey_detail', args=[self.survey.pk]), fetch_redirect_response=False,
        )
        results = self.client.get(reverse('surveys:survey_results', args=[self.survey.pk]))
        self.assertEqual(results.status_code, 200)
        self.assertContains(results, 'PRIVATE_RESULT_VALUE')
        csv = self.client.get(reverse('surveys:survey_export_csv', args=[self.survey.pk]))
        self.assertEqual(csv.status_code, 200)
        self.assertIn('PRIVATE_RESULT_VALUE', csv.content.decode('utf-8-sig'))
        xlsx = self.client.get(reverse('surveys:survey_export_excel', args=[self.survey.pk]))
        self.assertEqual(xlsx.status_code, 200)
        sheet = load_workbook(BytesIO(xlsx.content)).active
        self.assertTrue(any('PRIVATE_RESULT_VALUE' in row for row in sheet.iter_rows(values_only=True)))
        self.assert_no_submission_effects(expected_responses=1)

    def test_editor_preview_bypasses_participation_whitelist_without_grants_or_writes(self):
        self.client.force_login(self.editor)
        before = dict(self.client.session)
        response = self.client.post(
            reverse('surveys:survey_preview', args=[self.survey.pk]),
            {f'question_{self.question.pk}': 'Preview answer'},
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['preview_mode'])
        self.assertTrue(response.context['preview_success'])
        self.assertEqual(dict(self.client.session), before)
        self.assert_no_submission_effects()
