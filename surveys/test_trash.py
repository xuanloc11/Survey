from datetime import timedelta
from urllib.parse import parse_qs

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from .models import Question, Response, ResponseAttachment, Survey, SurveyCollaborator


class SurveyTrashTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model()
        cls.creator = users.objects.create_user(username="trash-creator")
        cls.co_owner = users.objects.create_user(username="trash-co-owner")
        cls.editor = users.objects.create_user(username="trash-editor")
        cls.viewer = users.objects.create_user(username="trash-viewer")
        cls.outsider = users.objects.create_user(username="trash-outsider")
        cls.deleted_at = timezone.now()
        cls.survey = Survey.objects.create(
            creator=cls.creator,
            title="Khảo sát đã xóa",
            description="Project Delta customer feedback",
            is_deleted=True,
            deleted_at=cls.deleted_at,
            is_active=False,
            starts_at=cls.deleted_at + timedelta(days=2),
            expires_at=cls.deleted_at + timedelta(days=4),
            max_responses=30,
            password="existing-password-hash",
            whitelist_emails="team@example.com",
            allow_review_response=False,
            send_confirmation_email=True,
            one_response_only=False,
        )
        for user, role in (
            (cls.creator, SurveyCollaborator.ROLE_OWNER),
            (cls.co_owner, SurveyCollaborator.ROLE_OWNER),
            (cls.editor, SurveyCollaborator.ROLE_EDITOR),
            (cls.viewer, SurveyCollaborator.ROLE_VIEWER),
        ):
            SurveyCollaborator.objects.create(survey=cls.survey, user=user, role=role)
        cls.active_survey = Survey.objects.create(creator=cls.creator, title="Khảo sát đang mở")
        cls.other_survey = Survey.objects.create(
            creator=cls.outsider,
            title="Khảo sát riêng của người khác",
            is_deleted=True,
            deleted_at=cls.deleted_at,
            is_active=False,
        )
        cls.question = Question.objects.create(
            survey=cls.survey,
            text="Your feedback",
            question_type="text",
            order=1,
        )
        cls.upload_question = Question.objects.create(
            survey=cls.survey,
            text="Screenshot",
            question_type="upload",
            order=2,
        )
        cls.response = Response.objects.create(
            survey=cls.survey,
            respondent=cls.editor,
            response_data={str(cls.question.pk): "Keep this feedback"},
        )
        Response.objects.create(survey=cls.survey, response_data={})
        Response.objects.create(survey=cls.survey, response_data={})
        cls.attachment = ResponseAttachment.objects.create(
            response=cls.response,
            question=cls.upload_question,
            file="response_uploads/example.png",
            original_name="example.png",
            content_type="image/png",
        )

    def test_trash_requires_login(self):
        response = self.client.get(reverse("surveys:survey_trash"))
        self.assertEqual(response.status_code, 302)
        self.assertIn("next=", response.url)

    def test_creator_and_co_owner_see_only_their_deleted_surveys(self):
        for user in (self.creator, self.co_owner):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                response = self.client.get(reverse("surveys:survey_trash"))
                self.assertEqual(response.status_code, 200)
                self.assertTemplateUsed(response, "surveys/survey_management/survey_trash.html")
                surveys = list(response.context["surveys"])
                self.assertEqual([survey.pk for survey in surveys], [self.survey.pk])
                self.assertEqual(surveys[0].question_count, 2)
                self.assertEqual(surveys[0].response_count, 3)

    def test_editor_and_viewer_cannot_list_deleted_collaborations(self):
        for user in (self.editor, self.viewer):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                response = self.client.get(reverse("surveys:survey_trash"))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(list(response.context["surveys"]), [])

    def test_outsider_sees_only_own_deleted_survey(self):
        self.client.force_login(self.outsider)
        response = self.client.get(reverse("surveys:survey_trash"))
        self.assertEqual(
            [survey.pk for survey in response.context["surveys"]],
            [self.other_survey.pk],
        )

    def test_search_matches_description_and_preserves_normalized_query(self):
        self.client.force_login(self.creator)
        response = self.client.get(reverse("surveys:survey_trash"), {"q": "  Project   Delta  "})
        self.assertEqual([survey.pk for survey in response.context["surveys"]], [self.survey.pk])
        self.assertEqual(response.context["search_query"], "Project Delta")
        self.assertEqual(parse_qs(response.context["pagination_query"]), {"q": ["Project Delta"]})
        self.assertEqual(response.context["result_count"], 1)

    def test_search_can_return_no_results(self):
        self.client.force_login(self.creator)
        response = self.client.get(reverse("surveys:survey_trash"), {"q": "unknown"})
        self.assertEqual(list(response.context["surveys"]), [])
        self.assertEqual(response.context["result_count"], 0)

    def test_pagination_has_stable_order_when_deletion_times_match(self):
        extra_surveys = Survey.objects.bulk_create(
            [
                Survey(
                    creator=self.creator,
                    title=f"Deleted survey {index}",
                    is_deleted=True,
                    deleted_at=self.deleted_at,
                    is_active=False,
                )
                for index in range(13)
            ]
        )
        self.client.force_login(self.creator)
        first = self.client.get(reverse("surveys:survey_trash"))
        second = self.client.get(reverse("surveys:survey_trash"), {"page": 2})
        ordered_ids = [survey.pk for survey in first.context["surveys"]]
        ordered_ids += [survey.pk for survey in second.context["surveys"]]
        expected_ids = sorted([self.survey.pk] + [survey.pk for survey in extra_surveys], reverse=True)
        self.assertEqual(ordered_ids, expected_ids)
        self.assertEqual(len(first.context["surveys"]), 12)
        self.assertEqual(len(second.context["surveys"]), 2)
        self.assertTrue(first.context["is_paginated"])

    def test_invalid_page_values_are_handled(self):
        self.client.force_login(self.creator)
        for page in ("invalid", "-1", "999"):
            with self.subTest(page=page):
                response = self.client.get(reverse("surveys:survey_trash"), {"page": page})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.context["page_obj"].number, 1)

    def test_creator_can_restore_without_changing_survey_content(self):
        # Restoration must return even an inconsistently active deleted survey to draft.
        self.survey.is_active = True
        self.survey.save(update_fields=["is_active"])
        preserved_fields = (
            "title", "description", "creator_id", "created_at", "starts_at", "expires_at",
            "max_responses", "password", "whitelist_emails", "allow_review_response",
            "send_confirmation_email", "one_response_only",
        )
        original = {field: getattr(self.survey, field) for field in preserved_fields}
        question_ids = list(self.survey.questions.values_list("pk", flat=True))
        response_ids = list(self.survey.responses.values_list("pk", flat=True))
        collaborators = list(self.survey.collaborators.values_list("user_id", "role").order_by("user_id"))
        self.client.force_login(self.creator)
        response = self.client.post(reverse("surveys:survey_restore", args=[self.survey.pk]))
        self.assertRedirects(response, reverse("surveys:survey_list"), fetch_redirect_response=False)
        self.survey.refresh_from_db()
        self.assertFalse(self.survey.is_deleted)
        self.assertFalse(self.survey.is_active)
        self.assertIsNone(self.survey.deleted_at)
        self.assertEqual({field: getattr(self.survey, field) for field in preserved_fields}, original)
        self.assertEqual(list(self.survey.questions.values_list("pk", flat=True)), question_ids)
        self.assertEqual(list(self.survey.responses.values_list("pk", flat=True)), response_ids)
        self.assertEqual(
            list(self.survey.collaborators.values_list("user_id", "role").order_by("user_id")),
            collaborators,
        )
        self.response.refresh_from_db()
        self.attachment.refresh_from_db()
        self.assertEqual(self.response.response_data, {str(self.question.pk): "Keep this feedback"})
        self.assertEqual(self.attachment.file.name, "response_uploads/example.png")

    def test_co_owner_can_restore(self):
        self.client.force_login(self.co_owner)
        response = self.client.post(reverse("surveys:survey_restore", args=[self.survey.pk]))
        self.assertEqual(response.status_code, 302)
        self.survey.refresh_from_db()
        self.assertFalse(self.survey.is_deleted)
        self.assertFalse(self.survey.is_active)

    def test_editor_viewer_and_outsider_cannot_restore(self):
        for user in (self.editor, self.viewer, self.outsider):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                response = self.client.post(reverse("surveys:survey_restore", args=[self.survey.pk]))
                self.assertEqual(response.status_code, 403)
                self.survey.refresh_from_db()
                self.assertTrue(self.survey.is_deleted)
                self.assertEqual(self.survey.deleted_at, self.deleted_at)

    def test_get_cannot_restore(self):
        self.client.force_login(self.creator)
        response = self.client.get(reverse("surveys:survey_restore", args=[self.survey.pk]))
        self.assertEqual(response.status_code, 405)
        self.survey.refresh_from_db()
        self.assertTrue(self.survey.is_deleted)

    def test_restore_requires_login(self):
        response = self.client.post(reverse("surveys:survey_restore", args=[self.survey.pk]))
        self.assertEqual(response.status_code, 302)
        self.survey.refresh_from_db()
        self.assertTrue(self.survey.is_deleted)

    def test_restore_requires_csrf_token(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.creator)
        response = client.post(reverse("surveys:survey_restore", args=[self.survey.pk]))
        self.assertEqual(response.status_code, 403)
        self.survey.refresh_from_db()
        self.assertTrue(self.survey.is_deleted)

    def test_non_deleted_survey_cannot_be_restored(self):
        self.client.force_login(self.creator)
        response = self.client.post(reverse("surveys:survey_restore", args=[self.active_survey.pk]))
        self.assertEqual(response.status_code, 404)
        self.active_survey.refresh_from_db()
        self.assertTrue(self.active_survey.is_active)

    def test_delete_and_restore_lifecycle_preserves_responses_and_keeps_survey_closed(self):
        survey = self.active_survey
        question = Question.objects.create(survey=survey, text="Lifecycle feedback", question_type="text")
        saved_response = Response.objects.create(
            survey=survey,
            response_data={str(question.pk): "Original answer"},
        )
        self.client.force_login(self.creator)
        deleted = self.client.post(reverse("surveys:survey_delete", args=[survey.pk]))
        self.assertRedirects(deleted, reverse("surveys:survey_list"), fetch_redirect_response=False)
        trash = self.client.get(reverse("surveys:survey_trash"))
        self.assertIn(survey.pk, [item.pk for item in trash.context["surveys"]])
        public = Client()
        closed = public.get(reverse("surveys:survey_take", args=[survey.pk]))
        self.assertEqual(closed.status_code, 200)
        self.assertTrue(closed.context["survey_closed"])

        restored = self.client.post(reverse("surveys:survey_restore", args=[survey.pk]))
        self.assertRedirects(restored, reverse("surveys:survey_list"), fetch_redirect_response=False)
        trash = self.client.get(reverse("surveys:survey_trash"))
        self.assertNotIn(survey.pk, [item.pk for item in trash.context["surveys"]])
        survey_list = self.client.get(reverse("surveys:survey_list"))
        self.assertIn(survey.pk, [item.pk for item in survey_list.context["surveys"]])
        closed = public.get(reverse("surveys:survey_take", args=[survey.pk]))
        self.assertEqual(closed.status_code, 200)
        self.assertTrue(closed.context["survey_closed"])
        saved_response.refresh_from_db()
        self.assertEqual(saved_response.response_data, {str(question.pk): "Original answer"})
        self.assertTrue(Question.objects.filter(pk=question.pk, survey=survey).exists())
