from uuid import uuid4
from urllib.parse import quote
import logging

import requests

from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from django.contrib.auth.hashers import check_password
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from django.conf import settings
from django.urls import reverse
from django.core import signing
from django.core.mail import send_mail
from django.db import transaction
from django.http import HttpResponseForbidden, HttpResponseNotFound
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from ..forms import ResponseForm
from ..models import Survey, Response, ResponseAttachment
from ..permissions import get_survey_access
from ..response_access import (
    has_anonymous_response_receipt, remember_anonymous_response, valid_response_id,
)
from ..tokens import parse_survey_token
from .utils import get_client_ip


logger = logging.getLogger(__name__)


def _survey_password_grant(survey):
    return salted_hmac(
        'surveys.password-access', f'{survey.pk}:{survey.password}', algorithm='sha256',
    ).hexdigest()


def _record_response_confirmation(request, survey, response):
    status = 'not_requested'
    recipient = ''
    if not survey.allow_review_response and survey.send_confirmation_email:
        email = (request.user.email or '').strip() if request.user.is_authenticated else ''
        if not email:
            status = 'no_email'
        else:
            status = 'failed'
            try:
                from django.template.loader import render_to_string

                html_message = render_to_string('surveys/email/survey_confirmation.html', {
                    'survey': survey,
                    'user_email': email,
                    'completion_time': response.submitted_at,
                })
                sent = send_mail(
                    subject=f'Cảm ơn bạn đã tham gia: {survey.title}',
                    message=f'Cảm ơn bạn đã hoàn thành khảo sát "{survey.title}". Câu trả lời của bạn đã được ghi nhận.',
                    from_email=settings.DEFAULT_FROM_EMAIL,
                    recipient_list=[email],
                    html_message=html_message,
                    fail_silently=False,
                )
                if sent == 1:
                    status = 'sent'
                    recipient = email
            except Exception:
                # Sending email must not invalidate an already saved response.
                logger.warning('Could not send confirmation email for response %s', response.pk)
    request.session[f'survey_confirmation_email_{survey.pk}'] = {
        'response_id': response.pk, 'status': status, 'recipient': recipient,
    }


def _render_take_form(
    request, survey, questions, form, back_url, captcha_error=None,
    *, preview_mode=False, preview_success=False,
):
    for question in questions:
        field_name = f'question_{question.pk}'
        question.answer_field = form[field_name] if field_name in form.fields else None
    return render(request, 'surveys/survey_management/survey_take.html', {
        'survey': survey,
        'questions': questions,
        'response_form': form,
        'need_password': False,
        'back_url': back_url,
        'captcha_error': captcha_error,
        'uploads_cleared': bool(request.FILES),
        'preview_mode': preview_mode,
        'preview_success': preview_success,
        'TURNSTILE_SITE_KEY': settings.CLOUDFLARE_TURNSTILE_SITE_KEY,
    })


def _save_survey_response(request, survey, form):
    response_data = {}
    pending_attachments = []
    for question in form.questions:
        answer = form.cleaned_data.get(f'question_{question.pk}')
        if not answer:
            continue
        key = str(question.pk)
        if question.question_type == 'text':
            response_data[key] = answer
        elif question.question_type == 'single':
            response_data[key] = question.options[int(answer)]
        elif question.question_type == 'multiple':
            response_data[key] = [question.options[int(index)] for index in answer]
        elif question.question_type == 'upload':
            response_data[key] = answer.name
            pending_attachments.append((question, answer))

    attachments = []
    try:
        with transaction.atomic():
            response = Response.objects.create(
                survey=survey,
                respondent=request.user if request.user.is_authenticated else None,
                ip_address=get_client_ip(request),
                response_data=response_data,
            )
            for question, uploaded in pending_attachments:
                attachment = ResponseAttachment(
                    response=response,
                    question=question,
                    file=uploaded,
                    original_name=uploaded.name,
                    content_type=uploaded.content_type or '',
                )
                # Track before saving: storage may succeed before a DB insert fails.
                attachments.append(attachment)
                attachment.save()
        return response
    except Exception:
        # File storage does not roll back with the database transaction.
        for attachment in attachments:
            if attachment.file and attachment.file._committed:
                try:
                    attachment.file.delete(save=False)
                except Exception:
                    logger.exception('Could not clean up failed survey attachment')
        raise


@never_cache
def survey_take(request, pk):
    survey = get_object_or_404(Survey, pk=pk)
    session_key = f'survey_access_{survey.id}'
    done_session_key = f'survey_done_{survey.id}'

    default_back_url = (
        reverse('surveys:survey_list')
        if request.user.is_authenticated
        else reverse('surveys:home')
    )

    back_url = request.META.get('HTTP_REFERER')
    current_url = request.build_absolute_uri(request.get_full_path())
    if back_url:
        if back_url.rstrip('/') == current_url.rstrip('/'):
            back_url = None
    if not back_url:
        back_url = reverse('surveys:survey_detail', args=[survey.pk])

    if (not survey.is_active) or getattr(survey, 'is_deleted', False):
        return render(request, 'surveys/survey_management/survey_take.html', {
            'survey': survey,
            'questions': [],
            'survey_closed': True,
            'back_url': default_back_url,
        })

    if getattr(survey, 'starts_at', None) and survey.starts_at > timezone.now():
        return render(request, 'surveys/survey_management/survey_take.html', {
            'survey': survey,
            'questions': [],
            'survey_closed': True,
            'survey_closed_title': 'Khảo sát chưa mở',
            'survey_closed_message': 'Khảo sát chưa đến thời gian bắt đầu nên hiện không nhận phản hồi.',
            'back_url': default_back_url,
        })

    if not request.session.session_key:
        request.session.create()
    if 'anon_session_id' not in request.session:
        request.session['anon_session_id'] = uuid4().hex

    whitelist_raw = survey.whitelist_emails or ""
    whitelist = {email.strip().lower() for email in whitelist_raw.splitlines() if email.strip()}

    if whitelist and not request.user.is_authenticated:
        messages.error(request, 'Khảo sát này yêu cầu đăng nhập bằng email nằm trong danh sách.')
        next_url = quote(request.get_full_path(), safe="/?=&")
        return redirect(f"{reverse('surveys:login')}?next={next_url}")

    responses_count = survey.responses.count()
    if survey.max_responses and responses_count >= survey.max_responses:
        messages.error(request, 'Khảo sát đã đạt tới giới hạn số phản hồi.')
        return redirect('surveys:survey_detail', pk=pk)
    if survey.password:
        stored_grant = request.session.get(session_key)
        current_grant = _survey_password_grant(survey)
        has_access = isinstance(stored_grant, str) and constant_time_compare(stored_grant, current_grant)
        if not has_access:
            request.session.pop(session_key, None)
            if request.method == 'POST' and 'survey_password' in request.POST:
                entered_password = request.POST.get('survey_password', '')
                if entered_password and check_password(entered_password, survey.password):
                    request.session[session_key] = current_grant
                    messages.success(request, 'Đã xác nhận mật khẩu khảo sát.')
                    return redirect('surveys:survey_take', pk=pk)
                else:
                    messages.error(request, 'Mật khẩu không đúng. Vui lòng thử lại.')
            return render(request, 'surveys/survey_management/survey_take.html', {
                'survey': survey,
                'questions': [],
                'need_password': True,
                'back_url': back_url,
            })

    if survey.expires_at and survey.expires_at < timezone.now():
        messages.error(request, 'Khảo sát này đã hết hạn!')
        return redirect('surveys:survey_detail', pk=pk)

    if whitelist and request.user.is_authenticated:
        user_email = (request.user.email or '').strip().lower()
        if not user_email:
            messages.error(request, 'Tài khoản của bạn chưa có email nên không thể tham gia khảo sát whitelist. Vui lòng cập nhật email trong hồ sơ.')
            return redirect('surveys:profile')
        if user_email not in whitelist and request.user != survey.creator:
            messages.error(request, 'Email của bạn không nằm trong whitelist tham gia khảo sát.')
            return redirect('surveys:survey_detail', pk=pk)

    if request.user.is_authenticated:
        existing_response = Response.objects.filter(survey=survey, respondent=request.user).first()
        if existing_response and survey.one_response_only:
            if survey.creator == request.user:
                messages.info(request, 'Bạn đã tham gia khảo sát này rồi!')
                return redirect('surveys:survey_results', pk=pk)
            if survey.allow_review_response:
                messages.info(request, 'Bạn đã tham gia khảo sát này rồi! Đang chuyển đến xem lại câu trả lời của bạn.')
                return redirect('surveys:survey_review_response', response_id=existing_response.id)
            else:
                messages.info(request, 'Bạn đã tham gia khảo sát này rồi!')
                return redirect('surveys:survey_thankyou', pk=pk)
    else:
        if request.session.get(done_session_key) and survey.one_response_only:
            response_id_key = f'survey_response_{survey.id}'
            response_id = request.session.get(response_id_key)
            own_response = (
                survey.responses.filter(pk=response_id, respondent__isnull=True).first()
                if valid_response_id(response_id) else None
            )
            if own_response and has_anonymous_response_receipt(request, own_response):
                if survey.allow_review_response:
                    messages.info(request, 'Bạn đã tham gia khảo sát này rồi! Đang chuyển đến xem lại câu trả lời của bạn.')
                    return redirect('surveys:survey_review_response', response_id=own_response.pk)
                else:
                    messages.info(request, 'Bạn đã tham gia khảo sát này rồi!')
                    return redirect('surveys:survey_thankyou', pk=pk)
            messages.info(request, 'Bạn đã tham gia khảo sát này rồi từ phiên trình duyệt này!')
            return redirect('surveys:survey_detail', pk=pk)

    questions = list(survey.questions.order_by('order', 'pk'))
    form = ResponseForm(
        request.POST if request.method == 'POST' else None,
        request.FILES if request.method == 'POST' else None,
        survey=survey,
        questions=questions,
    )

    if request.method == 'POST':
        form_valid = form.is_valid()
        captcha_error = None
        if not request.user.is_authenticated:
            cf_response = request.POST.get('cf-turnstile-response')
            if not cf_response:
                captcha_error = 'Vui lòng hoàn thành xác minh captcha.'
            else:
                try:
                    verify_result = requests.post(
                        'https://challenges.cloudflare.com/turnstile/v0/siteverify',
                        data={
                            'secret': settings.CLOUDFLARE_TURNSTILE_SECRET_KEY,
                            'response': cf_response,
                            'remoteip': get_client_ip(request),
                        },
                        timeout=10,
                    ).json()
                    if not isinstance(verify_result, dict) or not verify_result.get('success'):
                        captcha_error = 'Xác minh captcha thất bại. Vui lòng thử lại.'
                except (requests.RequestException, ValueError):
                    captcha_error = 'Không thể xác minh captcha. Vui lòng thử lại sau.'

        if not form_valid or captcha_error:
            return _render_take_form(request, survey, questions, form, back_url, captcha_error)

        try:
            response = _save_survey_response(request, survey, form)
        except Exception:
            logger.exception('Could not save response for survey %s', survey.pk)
            form.add_error(None, 'Không thể lưu phản hồi. Vui lòng thử lại; nếu có tệp đính kèm, hãy chọn lại tệp.')
            return _render_take_form(request, survey, questions, form, back_url)

        request.session[done_session_key] = True
        response_id_key = f'survey_response_{survey.id}'
        request.session[response_id_key] = response.id
        remember_anonymous_response(request, response)
        _record_response_confirmation(request, survey, response)

        messages.success(request, 'Cảm ơn bạn đã tham gia khảo sát!')

        if survey.allow_review_response:
            return redirect('surveys:survey_review_response', response_id=response.id)
        return redirect('surveys:survey_thankyou', pk=pk)

    return _render_take_form(request, survey, questions, form, back_url)


def survey_take_token(request, token):
    try:
        pk = signing.loads(token, salt="survey-share", max_age=None)
    except signing.BadSignature:
        messages.error(request, 'Link khảo sát không hợp lệ hoặc đã bị thay đổi.')
        return redirect('surveys:home')
    return redirect('surveys:survey_take', pk=pk)


@require_GET
def survey_edit_token(request, token):
    """
    Shared EDIT link (like Google Forms):
    - If not logged in: force login
    - If logged in but not editor/owner: deny
    - If allowed: open builder (survey_detail will render builder for can_edit)
    """
    try:
        pk = parse_survey_token(token)
    except (signing.BadSignature, TypeError, ValueError):
        messages.error(request, 'Link khảo sát không hợp lệ hoặc đã bị thay đổi.')
        return redirect('surveys:home')

    if not request.user.is_authenticated:
        next_url = quote(request.get_full_path(), safe="/?=&")
        return redirect(f"{reverse('surveys:login')}?next={next_url}")

    survey = get_object_or_404(Survey, pk=pk, is_deleted=False)
    if not get_survey_access(request.user, survey).can_edit:
        return HttpResponseForbidden('Bạn không có quyền chỉnh sửa khảo sát này.')

    return redirect('surveys:survey_detail', pk=pk)


@never_cache
@require_GET
def survey_review_response(request, response_id):
    if not valid_response_id(response_id):
        return HttpResponseNotFound('Không tìm thấy phản hồi.')
    response = Response.objects.select_related('survey', 'survey__creator').filter(
        pk=response_id, survey__is_deleted=False,
    ).first()
    if response is None:
        return HttpResponseNotFound('Không tìm thấy phản hồi.')
    survey = response.survey
    can_view_results = get_survey_access(request.user, survey).can_view_results
    anonymous_receipt = has_anonymous_response_receipt(request, response)
    is_own_response = anonymous_receipt or (
        request.user.is_authenticated and response.respondent_id == request.user.pk
    )
    if not can_view_results and not (survey.allow_review_response and is_own_response):
        return HttpResponseNotFound('Không tìm thấy phản hồi.')

    questions = survey.questions.filter(
        question_type__in=['text', 'single', 'multiple', 'upload'],
    ).order_by('order', 'pk')
    response_data = response.response_data if isinstance(response.response_data, dict) else {}

    attachments = (
        ResponseAttachment.objects
        .filter(response=response)
        .select_related("question")
    )
    attachments_by_qid = {att.question_id: att for att in attachments}

    questions_with_answers = []
    for question in questions:
        value = response_data.get(str(question.pk))
        if question.question_type in ['text', 'single', 'multiple']:
            answer = value if isinstance(value, str) else ''
            selected_answers = []
            if question.question_type == 'single' and isinstance(value, str):
                selected_answers = [value]
            elif question.question_type == 'multiple' and isinstance(value, list):
                selected_answers = list(dict.fromkeys(item for item in value if isinstance(item, str)))
            questions_with_answers.append({
                'question': question, 'answer': answer,
                'selected_answers': selected_answers,
                'is_answered': bool(answer.strip()) if question.question_type == 'text' else bool(selected_answers),
            })
        elif question.question_type == 'upload':
            att = attachments_by_qid.get(question.id)
            if att and not att.file:
                att = None
            is_image = bool(att and (att.content_type or "").startswith("image/"))
            is_video = bool(att and (att.content_type or "").startswith("video/"))
            questions_with_answers.append({
                'question': question,
                'answer': value if isinstance(value, str) else '',
                'is_answered': bool(att and att.file) or bool(isinstance(value, str) and value.strip()),
                'attachment': att,
                'is_image': is_image,
                'is_video': is_video,
            })

    return render(request, 'surveys/survey_management/survey_review.html', {
        'survey': survey,
        'response': response,
        'questions_with_answers': questions_with_answers,
        'can_view_results': can_view_results,
        'is_own_response': is_own_response,
        'anonymous_receipt': anonymous_receipt,
        'back_url': reverse('surveys:survey_results', args=[survey.pk]) if can_view_results else reverse('surveys:survey_detail', args=[survey.pk]),
        'back_label': 'Xem kết quả khảo sát' if can_view_results else 'Quay lại khảo sát',
    })


@never_cache
@require_GET
def survey_thankyou(request, pk):
    if not valid_response_id(pk):
        return HttpResponseNotFound('Không tìm thấy xác nhận phản hồi.')
    survey = Survey.objects.filter(pk=pk, is_deleted=False).first()
    if survey is None:
        return HttpResponseNotFound('Không tìm thấy xác nhận phản hồi.')

    response = None
    latest_id = request.session.get(f'survey_response_{survey.pk}')
    if valid_response_id(latest_id):
        latest = survey.responses.filter(pk=latest_id).first()
        if latest and (
            has_anonymous_response_receipt(request, latest)
            or (request.user.is_authenticated and latest.respondent_id == request.user.pk)
        ):
            response = latest
    if response is None and request.user.is_authenticated:
        response = survey.responses.filter(respondent=request.user).order_by('-submitted_at', '-pk').first()
    if response is None:
        return HttpResponseNotFound('Không tìm thấy xác nhận phản hồi.')

    status = 'unknown'
    recipient = ''
    confirmation = request.session.get(f'survey_confirmation_email_{survey.pk}')
    if (
        isinstance(confirmation, dict)
        and valid_response_id(confirmation.get('response_id'))
        and confirmation['response_id'] == response.pk
        and confirmation.get('status') in ('sent', 'failed', 'no_email', 'not_requested')
    ):
        saved_recipient = confirmation.get('recipient')
        if confirmation['status'] != 'sent':
            status = confirmation['status']
        elif isinstance(saved_recipient, str) and saved_recipient.strip():
            status = 'sent'
            recipient = saved_recipient
    return render(request, 'surveys/survey_management/survey_thankyou.html', {
        'survey': survey,
        'response': response,
        'completion_time': response.submitted_at,
        'confirmation_email_status': status,
        'confirmation_email_recipient': recipient,
    })


