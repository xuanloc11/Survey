import hashlib
import json
import logging
from functools import wraps
from pathlib import Path

from django.shortcuts import get_object_or_404
from django.contrib.auth.decorators import login_required
from django.views.decorators.http import require_http_methods
from django.http import Http404, JsonResponse
from django.core.files.storage import FileSystemStorage
from django.conf import settings
from django.db import transaction
from django.db.models import Max

from ..builder_validation import (
    BuilderValidationError, invalid, parse_json_object, validate_boolean,
    validate_choice_index, validate_choice_question, validate_choice_text,
    validate_order, validate_question_fields, validate_reorder, validate_request_id,
)
from ..models import Survey, Question, QuestionCreationReceipt
from ..forms import QuestionImageUploadForm
from ..permissions import get_survey_access


logger = logging.getLogger(__name__)


def _json_errors(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        try:
            return view(request, *args, **kwargs)
        except BuilderValidationError as error:
            return JsonResponse({
                'success': False, 'error': str(error), 'errors': error.errors,
            }, status=400)
        except Http404:
            raise
        except Exception:
            logger.exception('Survey builder mutation failed: %s', view.__name__)
            return JsonResponse({
                'success': False,
                'error': 'Không thể lưu thay đổi lúc này. Vui lòng thử lại.',
            }, status=500)
    return wrapped


def _forbidden():
    return JsonResponse({'success': False, 'error': 'Không có quyền'}, status=403)


def _question_data(question, *, include_correct_answers=False):
    data = {
        'id': question.pk,
        'text': question.text,
        'question_type': question.question_type,
        'is_required': question.is_required,
        'order': question.order,
        'options': question.options or [],
        'subtitle': question.subtitle,
        'media_url': question.media_url,
    }
    if include_correct_answers:
        data['correct_answers'] = []
    return data


def _get_question(pk):
    return get_object_or_404(
        Question.objects.select_related('survey'), pk=pk, survey__is_deleted=False,
    )


def _lock_survey(pk):
    return get_object_or_404(Survey.objects.select_for_update(), pk=pk, is_deleted=False)


def _lock_question(question):
    # Always lock the parent before a question so add, delete and full reorder
    # use the same lock order and cannot reorder a partially changed question set.
    _lock_survey(question.survey_id)
    return get_object_or_404(
        Question.objects.select_for_update(), pk=question.pk, survey_id=question.survey_id,
    )


@login_required
@require_http_methods(['POST'])
@_json_errors
def question_add_ajax(request, survey_pk):
    survey = get_object_or_404(Survey, pk=survey_pk, is_deleted=False)
    if not get_survey_access(request.user, survey).can_edit:
        return _forbidden()

    data = parse_json_object(request.body)
    fields = validate_question_fields(data, creating=True)
    request_id = validate_request_id(data)
    payload_hash = hashlib.sha256(json.dumps(
        fields, sort_keys=True, separators=(',', ':'), ensure_ascii=True,
    ).encode('utf-8')).hexdigest()
    with transaction.atomic():
        survey = _lock_survey(survey.pk)
        if request_id is not None:
            receipt = QuestionCreationReceipt.objects.filter(
                survey=survey, user=request.user, request_id=request_id,
            ).select_related('question').first()
            if receipt is not None:
                if receipt.payload_hash != payload_hash:
                    return JsonResponse({
                        'success': False,
                        'error': 'Mã thao tác này đã dùng cho nội dung khác. Vui lòng tải lại để kiểm tra.',
                    }, status=409)
                if receipt.question is None:
                    return JsonResponse({
                        'success': False,
                        'error': 'Câu hỏi của thao tác này đã bị xóa. Vui lòng tải lại để kiểm tra.',
                    }, status=409)
                return JsonResponse({'success': True, 'question': _question_data(receipt.question)})
        if 'order' not in fields:
            highest_order = survey.questions.aggregate(highest=Max('order'))['highest']
            fields['order'] = validate_order((highest_order if highest_order is not None else 0) + 1)
        question = Question.objects.create(survey=survey, **fields)
        if request_id is not None:
            QuestionCreationReceipt.objects.create(
                survey=survey, user=request.user, request_id=request_id,
                payload_hash=payload_hash, question=question,
            )
    return JsonResponse({'success': True, 'question': _question_data(question)})


@login_required
@require_http_methods(['POST'])
@_json_errors
def question_update_ajax(request, pk):
    question = _get_question(pk)
    if not get_survey_access(request.user, question.survey).can_edit:
        return _forbidden()

    fields = validate_question_fields(parse_json_object(request.body))
    with transaction.atomic():
        question = _lock_question(question)
        for field, value in fields.items():
            setattr(question, field, value)
        question.correct_answers = []  # Quiz editing remains disabled.
        question.save(update_fields=[*fields, 'correct_answers'])
    return JsonResponse({
        'success': True, 'question': _question_data(question, include_correct_answers=True),
    })


@login_required
@require_http_methods(['POST'])
@_json_errors
def question_delete_ajax(request, pk):
    question = _get_question(pk)
    if not get_survey_access(request.user, question.survey).can_edit:
        return _forbidden()
    with transaction.atomic():
        question = _lock_question(question)
        question.delete()
    return JsonResponse({'success': True})


@login_required
@require_http_methods(['POST'])
@_json_errors
def question_reorder_ajax(request, survey_pk):
    survey = get_object_or_404(Survey, pk=survey_pk, is_deleted=False)
    if not get_survey_access(request.user, survey).can_edit:
        return _forbidden()

    data = parse_json_object(request.body)
    with transaction.atomic():
        survey = _lock_survey(survey.pk)
        questions = list(survey.questions.select_for_update().order_by('pk'))
        orders = validate_reorder(data, questions)
        for question in questions:
            question.order = orders[question.pk]
        if questions:
            Question.objects.bulk_update(questions, ['order'])
    return JsonResponse({'success': True})


@login_required
@require_http_methods(['POST'])
@_json_errors
def survey_publish_toggle_ajax(request, pk):
    survey = get_object_or_404(Survey, pk=pk, is_deleted=False)
    if not get_survey_access(request.user, survey).can_publish:
        return _forbidden()

    data = parse_json_object(request.body)
    if 'is_active' not in data:
        invalid('is_active', 'Vui lòng gửi trạng thái hoạt động true hoặc false.')
    is_active = validate_boolean(data['is_active'], 'is_active')
    with transaction.atomic():
        survey = _lock_survey(survey.pk)
        survey.is_active = is_active
        survey.save(update_fields=['is_active'])
    return JsonResponse({'success': True, 'is_active': survey.is_active})


@login_required
@require_http_methods(['POST'])
@_json_errors
def question_image_upload_ajax(request, pk):
    question = _get_question(pk)
    if not get_survey_access(request.user, question.survey).can_edit:
        return _forbidden()

    form = QuestionImageUploadForm(request.POST, request.FILES)
    if not form.is_valid():
        errors = {name: list(messages) for name, messages in form.errors.items()}
        return JsonResponse({
            'success': False, 'error': errors['image'][0], 'errors': errors,
        }, status=400)
    image_file = form.cleaned_data['image']

    fs = FileSystemStorage(
        location=Path(settings.MEDIA_ROOT) / 'question_images',
        base_url=settings.MEDIA_URL.rstrip('/') + '/question_images/',
    )
    filename = None
    try:
        with transaction.atomic():
            question = _lock_question(question)
            filename = fs.save(image_file.name, image_file)
            file_url = fs.url(filename)
            question.media_url = file_url
            question.save(update_fields=['media_url'])
    except Exception:
        if filename is not None:
            try:
                fs.delete(filename)
            except Exception:
                logger.exception('Could not remove failed question image upload')
        raise
    return JsonResponse({'success': True, 'url': file_url})


@login_required
@require_http_methods(['POST'])
@_json_errors
def choice_add_ajax(request, question_pk):
    question = _get_question(question_pk)
    if not get_survey_access(request.user, question.survey).can_edit:
        return _forbidden()

    data = parse_json_object(request.body)
    text = validate_choice_text(data.get('text'))
    with transaction.atomic():
        question = _lock_question(question)
        validate_choice_question(question)
        question.options = [*(question.options or []), text]
        question.save(update_fields=['options'])
    return JsonResponse({
        'success': True,
        'choice': {'text': text, 'index': len(question.options) - 1},
        'options': question.options,
    })


@login_required
@require_http_methods(['POST'])
@_json_errors
def choice_delete_ajax(request, pk):
    question = _get_question(pk)
    if not get_survey_access(request.user, question.survey).can_edit:
        return _forbidden()

    data = parse_json_object(request.body)
    with transaction.atomic():
        question = _lock_question(question)
        validate_choice_question(question)
        options = list(question.options or [])
        index = validate_choice_index(data, options)
        removed_option = options.pop(index)
        question.options = options
        question.save(update_fields=['options'])
    return JsonResponse({
        'success': True, 'removed_option': removed_option, 'options': question.options,
    })
