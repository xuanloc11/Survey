from io import BytesIO

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile, UploadedFile
from django.http import QueryDict
from django.test import SimpleTestCase, TestCase

from .forms import ResponseForm
from .models import Question, Survey


class ResponseFormValidationTests(SimpleTestCase):
    def question(self, question_type, *, required=True, pk=1, options=None):
        return Question(
            pk=pk,
            text=f"Question {pk}",
            question_type=question_type,
            is_required=required,
            options=options if options is not None else ["First", "Second", "Third"],
        )

    def form(self, question, data=None, files=None):
        return ResponseForm(data=data, files=files, survey=Survey(), questions=[question])

    def test_required_text_rejects_whitespace(self):
        for value in ("", "  \t\n", "\u00a0"):
            with self.subTest(value=value):
                form = self.form(self.question("text"), {"question_1": value})
                self.assertFalse(form.is_valid())
                self.assertEqual(form.errors["question_1"], ["Vui lòng trả lời câu hỏi này."])

    def test_text_is_trimmed_without_losing_multiline_content(self):
        form = self.form(self.question("text"), {"question_1": "  Hello\nWorld  "})
        self.assertTrue(form.is_valid())
        self.assertEqual(form.cleaned_data["question_1"], "Hello\nWorld")

    def test_required_choices_cannot_be_omitted(self):
        for question_type in ("single", "multiple"):
            with self.subTest(question_type=question_type):
                form = self.form(self.question(question_type), {})
                self.assertFalse(form.is_valid())
                self.assertIn("question_1", form.errors)

    def test_single_choice_accepts_zero_and_returns_string_index(self):
        form = self.form(self.question("single"), {"question_1": "0"})
        self.assertTrue(form.is_valid())
        self.assertEqual(form.cleaned_data["question_1"], "0")

    def test_single_choice_rejects_invalid_indices_even_when_optional(self):
        for required in (True, False):
            for value in ("-1", "3", "x", "1.0", "01", "+1"):
                with self.subTest(required=required, value=value):
                    form = self.form(self.question("single", required=required), {"question_1": value})
                    self.assertFalse(form.is_valid())
                    self.assertEqual(form.errors["question_1"], [
                        "Lựa chọn không hợp lệ. Vui lòng chọn đáp án trong danh sách."
                    ])

    def test_multiple_choice_rejects_any_invalid_index_even_when_others_are_valid(self):
        for required in (True, False):
            for value in ("-1", "3", "x", "1.0", "01", "+1", ""):
                with self.subTest(required=required, value=value):
                    form = self.form(self.question("multiple", required=required), {"question_1": ["0", value]})
                    self.assertFalse(form.is_valid())
                    self.assertNotIn("question_1", form.cleaned_data)

    def test_multiple_choices_deduplicate_while_preserving_submitted_order(self):
        data = QueryDict(mutable=True)
        data.setlist("question_1", ["2", "0", "2", "1", "0"])
        form = self.form(self.question("multiple"), data)
        self.assertTrue(form.is_valid())
        self.assertEqual(form.cleaned_data["question_1"], ["2", "0", "1"])

    def test_multiple_choice_rejects_a_scalar_instead_of_a_list(self):
        form = self.form(self.question("multiple"), {"question_1": "0"})
        self.assertFalse(form.is_valid())
        self.assertEqual(form.errors["question_1"], ["Vui lòng chọn các đáp án trong danh sách."])

    def test_optional_fields_may_be_omitted(self):
        questions = [
            self.question(question_type, required=False, pk=index)
            for index, question_type in enumerate(("text", "single", "multiple", "upload"), start=1)
        ]
        form = ResponseForm(data={}, survey=Survey(), questions=questions)
        self.assertTrue(form.is_valid())
        self.assertEqual(form.cleaned_data, {
            "question_1": "", "question_2": "", "question_3": [], "question_4": None,
        })

    def test_optional_blank_text_and_single_choice_are_empty(self):
        for question_type, value in (("text", " \t\n "), ("single", "")):
            with self.subTest(question_type=question_type):
                form = self.form(self.question(question_type, required=False), {"question_1": value})
                self.assertTrue(form.is_valid())
                self.assertEqual(form.cleaned_data["question_1"], "")

    def test_choice_with_no_configured_options_rejects_submitted_answer(self):
        for question_type, value in (("single", "0"), ("multiple", ["0"])):
            with self.subTest(question_type=question_type):
                form = self.form(self.question(question_type, options=[]), {"question_1": value})
                self.assertFalse(form.is_valid())

    def test_upload_required_validation(self):
        form = self.form(self.question("upload"), {})
        self.assertFalse(form.is_valid())
        self.assertEqual(form.errors["question_1"], ["Vui lòng tải lên tệp cho câu hỏi này."])

    def test_image_and_video_uploads_are_returned_as_files(self):
        for name, content_type in (("sample.png", "image/png"), ("sample.mp4", "video/mp4")):
            with self.subTest(content_type=content_type):
                uploaded = SimpleUploadedFile(name, b"sample-content", content_type=content_type)
                form = self.form(self.question("upload"), {}, {"question_1": uploaded})
                self.assertTrue(form.is_valid(), form.errors)
                self.assertIs(form.cleaned_data["question_1"], uploaded)

    def test_non_media_and_missing_mime_uploads_are_rejected_even_when_optional(self):
        for content_type in ("text/plain", "application/pdf", "application/octet-stream", "", "image/", "video"):
            with self.subTest(content_type=content_type):
                uploaded = SimpleUploadedFile("sample.dat", b"sample", content_type=content_type)
                form = self.form(self.question("upload", required=False), {}, {"question_1": uploaded})
                self.assertFalse(form.is_valid())
                self.assertEqual(form.errors["question_1"], ["Chỉ chấp nhận tệp ảnh hoặc video."])

    def test_file_limit_is_inclusive_and_rejects_larger_uploads(self):
        for size, expected_valid in ((20 * 1024 * 1024, True), (20 * 1024 * 1024 + 1, False)):
            with self.subTest(size=size):
                uploaded = UploadedFile(BytesIO(b"sample"), "sample.png", "image/png", size)
                form = self.form(self.question("upload"), {}, {"question_1": uploaded})
                self.assertEqual(form.is_valid(), expected_valid)
                if not expected_valid:
                    self.assertEqual(form.errors["question_1"], ["Tệp tải lên không được vượt quá 20 MiB."])

    def test_empty_file_is_invalid_even_when_optional(self):
        uploaded = SimpleUploadedFile("empty.png", b"", content_type="image/png")
        form = self.form(self.question("upload", required=False), {}, {"question_1": uploaded})
        self.assertFalse(form.is_valid())
        self.assertEqual(form.errors["question_1"], ["Tệp tải lên không được để trống."])

    def test_file_name_length_limit(self):
        for length, expected_valid in ((100, True), (101, False)):
            with self.subTest(length=length):
                uploaded = SimpleUploadedFile("x" * (length - 4) + ".png", b"sample", content_type="image/png")
                form = self.form(self.question("upload"), {}, {"question_1": uploaded})
                self.assertEqual(form.is_valid(), expected_valid)

    def test_display_only_questions_create_no_answer_fields(self):
        questions = [
            self.question(question_type, pk=index)
            for index, question_type in enumerate(("section", "description", "image", "video"), start=1)
        ]
        form = ResponseForm(data={}, survey=Survey(), questions=questions)
        self.assertTrue(form.is_valid())
        self.assertEqual(form.cleaned_data, {})
        self.assertEqual(form.questions, questions)

    def test_explicit_empty_question_list_does_not_query_survey(self):
        form = ResponseForm(data={}, survey=Survey(), questions=[])
        self.assertTrue(form.is_valid())
        self.assertEqual(form.questions, [])

    def test_invalid_form_preserves_other_answers_in_bound_fields(self):
        questions = [
            self.question("text", pk=1),
            self.question("single", pk=2),
            self.question("multiple", pk=3),
            self.question("text", pk=4),
        ]
        form = ResponseForm(
            data={"question_1": "Written feedback", "question_2": "0", "question_3": ["2", "0"]},
            survey=Survey(),
            questions=questions,
        )
        self.assertFalse(form.is_valid())
        self.assertEqual(form["question_1"].value(), "Written feedback")
        self.assertEqual(form["question_2"].value(), "0")
        self.assertEqual(form["question_3"].value(), ["2", "0"])
        self.assertTrue(form["question_4"].errors)
        self.assertIn('aria-invalid="true"', str(form["question_4"]))


class ResponseFormQuestionSnapshotTests(TestCase):
    def test_default_questions_are_loaded_once_in_stable_order(self):
        creator = get_user_model().objects.create_user(username="response-form-creator")
        survey = Survey.objects.create(creator=creator, title="Question snapshot")
        later = Question.objects.create(survey=survey, text="Later", order=2)
        first = Question.objects.create(survey=survey, text="First", order=1)
        same_order = Question.objects.create(survey=survey, text="Second", order=1)
        with self.assertNumQueries(1):
            form = ResponseForm(survey=survey)
        self.assertEqual([question.pk for question in form.questions], [first.pk, same_order.pk, later.pk])
        with self.assertNumQueries(0):
            self.assertEqual(len(list(form)), 3)
