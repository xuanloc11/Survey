from datetime import datetime, timedelta, timezone as datetime_timezone
from html.parser import HTMLParser
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import check_password, make_password
from django.test import TestCase, override_settings
from django.urls import resolve, reverse
from django.utils import timezone

from .forms import SurveyForm
from .models import Survey, SurveyCollaborator
from .tokens import make_survey_token, parse_survey_token


class _ScheduleInputs(HTMLParser):
    def __init__(self):
        super().__init__()
        self.inputs = {}

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == 'input' and attributes.get('name') in ('starts_at', 'expires_at', 'is_active'):
            self.inputs[attributes['name']] = attributes


@override_settings(TIME_ZONE='UTC')
class SurveyScheduleTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.owner = users.create_user('schedule-owner')
        cls.editor = users.create_user('schedule-editor')
        cls.viewer = users.create_user('schedule-viewer')
        cls.now = datetime(2026, 12, 4, 5, 30, 20, 111111, tzinfo=datetime_timezone.utc)
        cls.starts_at = cls.now - timedelta(days=2, seconds=13, microseconds=123456)
        cls.expires_at = cls.now - timedelta(days=1, seconds=21, microseconds=654321)
        cls.survey = Survey.objects.create(
            creator=cls.owner, title='Existing scheduled survey', description='Original description',
            starts_at=cls.starts_at, expires_at=cls.expires_at,
        )
        SurveyCollaborator.objects.create(survey=cls.survey, user=cls.editor, role='editor')
        SurveyCollaborator.objects.create(survey=cls.survey, user=cls.viewer, role='viewer')

    def setUp(self):
        self.enterContext(timezone.override('Asia/Ho_Chi_Minh'))
        self.enterContext(patch('surveys.forms.timezone.now', return_value=self.now))
        self.edit_url = reverse('surveys:survey_edit', args=[self.survey.pk])
        self.builder_url = reverse('surveys:survey_detail_token', args=[make_survey_token(self.survey.pk)])

    def local_input(self, value):
        return timezone.localtime(value).strftime('%Y-%m-%dT%H:%M') if value else ''

    def payload(self, **changes):
        return {
            'title': 'Edited survey title', 'description': 'Updated description', 'is_active': 'on',
            'starts_at': self.local_input(self.starts_at), 'expires_at': self.local_input(self.expires_at),
            'max_responses': '', 'password': '', 'whitelist_emails': '',
            'allow_review_response': 'on', 'one_response_only': 'on', **changes,
        }

    def form(self, **changes):
        return SurveyForm(self.payload(**changes), instance=Survey.objects.get(pk=self.survey.pk))

    def assert_builder_redirect(self, response, survey_pk=None):
        self.assertEqual(response.status_code, 302)
        destination = resolve(response.url)
        self.assertEqual(destination.view_name, 'surveys:survey_detail_token')
        self.assertEqual(parse_survey_token(destination.kwargs['token']), survey_pk or self.survey.pk)

    def test_editing_title_and_description_accepts_unchanged_past_schedule(self):
        form = self.form()
        self.assertTrue(form.is_valid(), form.errors.as_json())
        self.assertEqual(form.cleaned_data['starts_at'], self.starts_at)
        self.assertEqual(form.cleaned_data['expires_at'], self.expires_at)

    def test_exact_saved_past_timestamps_are_accepted(self):
        form = self.form(starts_at=self.starts_at.isoformat(), expires_at=self.expires_at.isoformat())
        self.assertTrue(form.is_valid(), form.errors.as_json())
        saved = form.save()
        saved.refresh_from_db()
        self.assertEqual(saved.starts_at, self.starts_at)
        self.assertEqual(saved.expires_at, self.expires_at)
        self.assertEqual(saved.title, 'Edited survey title')
        self.assertEqual(saved.description, 'Updated description')

    def test_running_survey_keeps_its_original_start(self):
        future_end = self.now + timedelta(days=1)
        Survey.objects.filter(pk=self.survey.pk).update(expires_at=future_end)
        form = self.form(expires_at=self.local_input(future_end))
        self.assertTrue(form.is_valid(), form.errors.as_json())
        saved = form.save()
        self.assertEqual(saved.starts_at, self.starts_at)
        self.assertEqual(saved.expires_at, future_end)

    def test_expired_survey_can_be_extended_without_resetting_start(self):
        new_end = self.now + timedelta(days=3)
        form = self.form(expires_at=self.local_input(new_end))
        self.assertTrue(form.is_valid(), form.errors.as_json())
        saved = form.save()
        saved.refresh_from_db()
        self.assertEqual(saved.starts_at, self.starts_at)
        self.assertEqual(saved.expires_at, new_end.replace(second=0, microsecond=0))

    def test_unchanged_future_minutes_also_preserve_seconds_and_microseconds(self):
        future_start = self.now + timedelta(days=1)
        future_end = self.now + timedelta(days=2)
        Survey.objects.filter(pk=self.survey.pk).update(starts_at=future_start, expires_at=future_end)
        form = self.form(starts_at=self.local_input(future_start), expires_at=self.local_input(future_end))
        self.assertTrue(form.is_valid(), form.errors.as_json())
        saved = form.save()
        saved.refresh_from_db()
        self.assertEqual(saved.starts_at, future_start)
        self.assertEqual(saved.expires_at, future_end)

    def test_new_future_values_keep_the_submitted_precision(self):
        new_start = self.now + timedelta(days=1, seconds=12, microseconds=246810)
        new_end = self.now + timedelta(days=2, seconds=24, microseconds=135790)
        form = self.form(starts_at=new_start.isoformat(), expires_at=new_end.isoformat())
        self.assertTrue(form.is_valid(), form.errors.as_json())
        saved = form.save()
        self.assertEqual(saved.starts_at, new_start)
        self.assertEqual(saved.expires_at, new_end)

    def test_new_survey_cannot_use_past_dates(self):
        form = SurveyForm(self.payload())
        self.assertFalse(form.is_valid())
        self.assertIn('starts_at', form.errors)
        self.assertIn('expires_at', form.errors)
        self.assertEqual(Survey.objects.count(), 1)

    def test_manually_assigned_pk_is_not_a_saved_schedule_exception(self):
        instance = Survey(
            pk=self.survey.pk, creator=self.owner, title='Not persisted',
            starts_at=self.starts_at, expires_at=self.expires_at,
        )
        self.assertTrue(instance._state.adding)
        form = SurveyForm(self.payload(), instance=instance)
        self.assertFalse(form.is_valid())
        self.assertIn('starts_at', form.errors)
        self.assertIn('expires_at', form.errors)

    def test_adding_past_dates_to_previously_empty_fields_is_rejected(self):
        Survey.objects.filter(pk=self.survey.pk).update(starts_at=None, expires_at=None)
        form = self.form()
        self.assertFalse(form.is_valid())
        self.assertIn('starts_at', form.errors)
        self.assertIn('expires_at', form.errors)

    def test_changing_a_saved_date_to_another_past_minute_is_rejected(self):
        for name, original in (('starts_at', self.starts_at), ('expires_at', self.expires_at)):
            for delta in (timedelta(minutes=-1), timedelta(minutes=1)):
                with self.subTest(field=name, delta=delta):
                    form = self.form(**{name: self.local_input(original + delta)})
                    self.assertFalse(form.is_valid())
                    self.assertIn(name, form.errors)

    def test_different_explicit_seconds_in_the_same_past_minute_are_rejected(self):
        for name, original in (('starts_at', self.starts_at), ('expires_at', self.expires_at)):
            with self.subTest(field=name):
                changed = original.replace(second=1, microsecond=123)
                self.assertNotEqual(changed, original)
                form = self.form(**{name: changed.isoformat()})
                self.assertFalse(form.is_valid())
                self.assertIn(name, form.errors)

    def test_new_dates_still_use_the_existing_strict_now_boundary(self):
        current_minute = self.now.replace(second=0, microsecond=0)
        form = SurveyForm(self.payload(
            starts_at=self.local_input(current_minute), expires_at=self.local_input(current_minute),
        ))
        self.assertFalse(form.is_valid())
        self.assertIn('starts_at', form.errors)
        self.assertIn('expires_at', form.errors)
        exact_now = SurveyForm(self.payload(starts_at=self.now.isoformat(), expires_at=self.now.isoformat()))
        self.assertTrue(exact_now.is_valid(), exact_now.errors.as_json())

    def test_end_before_start_is_rejected_and_equal_future_dates_remain_allowed(self):
        future_start = self.now + timedelta(days=2)
        form = self.form(
            starts_at=self.local_input(future_start),
            expires_at=self.local_input(future_start - timedelta(hours=1)),
        )
        self.assertFalse(form.is_valid())
        self.assertIn('expires_at', form.errors)
        equal = self.form(starts_at=self.local_input(future_start), expires_at=self.local_input(future_start))
        self.assertTrue(equal.is_valid(), equal.errors.as_json())

    def test_malformed_dates_are_field_errors_on_a_bound_form(self):
        for name in ('starts_at', 'expires_at'):
            for malformed in ('not-a-date', '2026-02-30T12:00'):
                with self.subTest(field=name, value=malformed):
                    form = self.form(**{name: malformed})
                    self.assertTrue(form.is_bound)
                    self.assertFalse(form.is_valid())
                    self.assertIn(name, form.errors)
                    self.assertEqual(form[name].value(), malformed)
        self.survey.refresh_from_db()
        self.assertEqual(self.survey.starts_at, self.starts_at)
        self.assertEqual(self.survey.expires_at, self.expires_at)

    def test_saved_dates_can_be_cleared_individually_or_together(self):
        for names in (('starts_at',), ('expires_at',), ('starts_at', 'expires_at')):
            with self.subTest(fields=names):
                Survey.objects.filter(pk=self.survey.pk).update(starts_at=self.starts_at, expires_at=self.expires_at)
                form = self.form(**{name: '' for name in names})
                self.assertTrue(form.is_valid(), form.errors.as_json())
                saved = form.save()
                saved.refresh_from_db()
                for name in ('starts_at', 'expires_at'):
                    expected = None if name in names else getattr(self, name)
                    self.assertEqual(getattr(saved, name), expected)

    def test_datetime_local_uses_current_timezone_across_calendar_day_boundary(self):
        form = self.form(starts_at='2026-12-05T00:15', expires_at='2026-12-05T01:45')
        self.assertTrue(form.is_valid(), form.errors.as_json())
        saved = form.save()
        saved.refresh_from_db()
        self.assertEqual(saved.starts_at, datetime(2026, 12, 4, 17, 15, tzinfo=datetime_timezone.utc))
        self.assertEqual(saved.expires_at, datetime(2026, 12, 4, 18, 45, tzinfo=datetime_timezone.utc))

    def test_saved_past_widgets_render_local_minutes_and_permit_original_values(self):
        form = SurveyForm(instance=Survey.objects.get(pk=self.survey.pk))
        parser = _ScheduleInputs()
        parser.feed(str(form['starts_at']) + str(form['expires_at']))
        for name, original in (('starts_at', self.starts_at), ('expires_at', self.expires_at)):
            with self.subTest(field=name):
                attributes = parser.inputs[name]
                self.assertEqual(attributes['type'], 'datetime-local')
                self.assertEqual(attributes['value'], self.local_input(original))
                self.assertEqual(attributes['min'], self.local_input(original))
                self.assertLess(attributes['min'], self.local_input(self.now))
                self.assertRegex(attributes['value'], r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$')

    def test_empty_and_future_widgets_use_the_current_minute_minimum(self):
        future = self.now + timedelta(days=1)
        Survey.objects.filter(pk=self.survey.pk).update(starts_at=None, expires_at=future)
        form = SurveyForm(instance=Survey.objects.get(pk=self.survey.pk))
        for name in ('starts_at', 'expires_at'):
            with self.subTest(field=name):
                self.assertEqual(form.fields[name].widget.attrs['min'], self.local_input(self.now))
        parser = _ScheduleInputs()
        parser.feed(str(form['starts_at']) + str(form['expires_at']))
        self.assertEqual(parser.inputs['expires_at']['value'], self.local_input(future))

    def test_edit_and_builder_get_render_the_same_saved_schedule_widgets(self):
        self.client.force_login(self.owner)
        for url, context_name in ((self.edit_url, 'form'), (self.builder_url, 'settings_form')):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertFalse(response.context[context_name].is_bound)
                parser = _ScheduleInputs()
                parser.feed(response.content.decode())
                for name, original in (('starts_at', self.starts_at), ('expires_at', self.expires_at)):
                    self.assertEqual(parser.inputs[name]['value'], self.local_input(original))
                    self.assertEqual(parser.inputs[name]['min'], self.local_input(original))

    def test_owner_and_editor_can_save_title_and_description_with_past_schedule(self):
        for actor in (self.owner, self.editor):
            with self.subTest(actor=actor.username):
                self.client.force_login(actor)
                response = self.client.post(self.edit_url, self.payload(title=f'Edited by {actor.username}'))
                self.assert_builder_redirect(response)
                saved = Survey.objects.get(pk=self.survey.pk)
                self.assertEqual(saved.title, f'Edited by {actor.username}')
                self.assertEqual(saved.description, 'Updated description')
                self.assertEqual(saved.starts_at, self.starts_at)
                self.assertEqual(saved.expires_at, self.expires_at)

    def test_edit_form_renders_and_round_trips_active_and_draft_state(self):
        self.client.force_login(self.owner)
        for is_active in (True, False):
            with self.subTest(is_active=is_active):
                Survey.objects.filter(pk=self.survey.pk).update(is_active=is_active)
                response = self.client.get(self.edit_url)
                self.assertEqual(response.status_code, 200)
                parser = _ScheduleInputs()
                parser.feed(response.content.decode())
                self.assertIn('is_active', parser.inputs)
                active_input = parser.inputs['is_active']
                self.assertEqual(active_input['type'], 'checkbox')
                self.assertEqual('checked' in active_input, is_active)
                posted = self.payload(title='Title edited from rendered form')
                posted.pop('is_active')
                if 'checked' in active_input:
                    posted['is_active'] = active_input.get('value', 'on')
                saved_response = self.client.post(self.edit_url, posted)
                self.assert_builder_redirect(saved_response)
                saved = Survey.objects.get(pk=self.survey.pk)
                self.assertEqual(saved.is_active, is_active)
                self.assertEqual(saved.title, posted['title'])
                self.assertEqual(saved.starts_at, self.starts_at)
                self.assertEqual(saved.expires_at, self.expires_at)

    def test_viewer_cannot_get_or_post_the_edit_form(self):
        self.client.force_login(self.viewer)
        for method in ('get', 'post'):
            with self.subTest(method=method):
                response = getattr(self.client, method)(self.edit_url, self.payload() if method == 'post' else {})
                self.assertRedirects(
                    response, reverse('surveys:survey_detail', args=[self.survey.pk]),
                    fetch_redirect_response=False,
                )
        saved = Survey.objects.get(pk=self.survey.pk)
        self.assertEqual(saved.title, 'Existing scheduled survey')
        self.assertEqual(saved.starts_at, self.starts_at)
        self.assertEqual(saved.expires_at, self.expires_at)

    def test_invalid_edit_preserves_database_values_and_bound_submitted_fields(self):
        old_hash = make_password('original-password')
        Survey.objects.filter(pk=self.survey.pk).update(password=old_hash)
        self.client.force_login(self.owner)
        changed_start = self.local_input(self.starts_at + timedelta(minutes=1))
        response = self.client.post(self.edit_url, self.payload(starts_at=changed_start, password='replacement'))
        self.assertEqual(response.status_code, 200)
        form = response.context['form']
        self.assertTrue(form.is_bound)
        self.assertIn('starts_at', form.errors)
        self.assertEqual(form['title'].value(), 'Edited survey title')
        self.assertEqual(form['starts_at'].value(), changed_start)
        parser = _ScheduleInputs()
        parser.feed(response.content.decode())
        self.assertEqual(parser.inputs['starts_at']['value'], changed_start)
        self.assertEqual(parser.inputs['starts_at']['min'], self.local_input(self.starts_at))
        saved = Survey.objects.get(pk=self.survey.pk)
        self.assertEqual(saved.title, 'Existing scheduled survey')
        self.assertEqual(saved.starts_at, self.starts_at)
        self.assertEqual(saved.expires_at, self.expires_at)
        self.assertEqual(saved.password, old_hash)

    def test_blank_password_retains_exact_hash_for_title_and_schedule_edits(self):
        old_hash = make_password('original-password')
        Survey.objects.filter(pk=self.survey.pk).update(password=old_hash)
        self.client.force_login(self.owner)
        extended_end = self.local_input(self.now + timedelta(days=1))
        for changes in ({'title': 'Changed title'}, {'expires_at': extended_end}):
            with self.subTest(changes=changes):
                response = self.client.post(self.edit_url, self.payload(**changes))
                self.assert_builder_redirect(response)
                saved = Survey.objects.get(pk=self.survey.pk)
                self.assertEqual(saved.password, old_hash)
                self.assertTrue(check_password('original-password', saved.password))

    def test_replacement_password_is_hashed_once_and_verifies(self):
        old_hash = make_password('original-password')
        Survey.objects.filter(pk=self.survey.pk).update(password=old_hash)
        self.client.force_login(self.owner)
        with patch('surveys.views.survey.make_password', wraps=make_password) as hash_password:
            response = self.client.post(self.edit_url, self.payload(password='new-survey-password'))
        self.assert_builder_redirect(response)
        hash_password.assert_called_once_with('new-survey-password')
        saved = Survey.objects.get(pk=self.survey.pk)
        self.assertNotEqual(saved.password, old_hash)
        self.assertTrue(check_password('new-survey-password', saved.password))
        self.assertFalse(check_password('original-password', saved.password))

    def test_new_survey_with_blank_password_keeps_an_empty_password(self):
        self.client.force_login(self.owner)
        with patch('surveys.views.survey.make_password', wraps=make_password) as hash_password:
            response = self.client.post(
                reverse('surveys:survey_create'),
                self.payload(title='New unscheduled survey', starts_at='', expires_at=''),
            )
        created = Survey.objects.get(title='New unscheduled survey')
        self.assert_builder_redirect(response, created.pk)
        hash_password.assert_not_called()
        self.assertEqual(created.password, '')
        self.assertFalse(created.is_active)
        self.assertIsNone(created.starts_at)
        self.assertIsNone(created.expires_at)
