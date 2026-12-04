from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib.auth.hashers import make_password
from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import Case, CharField, Count, F, OuterRef, Q, Subquery, Value, When
from django.utils import timezone
from django.urls import reverse
from urllib.parse import urlencode

from ..models import Survey, SurveyCollaborator
from ..models import ResponseAttachment
from ..forms import SurveyForm
from ..permissions import SurveyAccess, get_survey_access
from ..tokens import make_survey_token, parse_survey_token


@login_required
def survey_list(request):
    search_query = request.GET.get('q', '').strip()[:200]
    status_filter = request.GET.get('status', 'all')
    status_labels = {
        'draft': ('Nháp / Đã tắt', 'secondary'),
        'scheduled': ('Chưa đến giờ mở', 'info'),
        'expired': ('Đã hết hạn', 'secondary'),
        'full': ('Đủ phản hồi', 'warning'),
        'active': ('Đang nhận phản hồi', 'success'),
    }
    if status_filter not in {'all', *status_labels}:
        status_filter = 'all'
    sort_order = request.GET.get('sort', 'newest')
    sort_fields = {
        'newest': ('-created_at', '-pk'),
        'oldest': ('created_at', 'pk'),
        'title': ('title', '-pk'),
        'responses': ('-response_count', '-pk'),
    }
    if sort_order not in sort_fields:
        sort_order = 'newest'
    memberships = SurveyCollaborator.objects.filter(user=request.user)
    now = timezone.now()
    surveys = (
        Survey.objects.filter(is_deleted=False)
        .filter(Q(creator=request.user) | Q(pk__in=memberships.values('survey_id')))
        .annotate(
            response_count=Count('responses', distinct=True),
            question_count=Count('questions', distinct=True),
            collaborator_role=Subquery(
                memberships.filter(survey_id=OuterRef('pk')).values('role')[:1]
            ),
        )
        .annotate(management_status=Case(
            When(is_active=False, then=Value('draft')),
            When(starts_at__gt=now, then=Value('scheduled')),
            When(expires_at__lt=now, then=Value('expired')),
            When(max_responses__gt=0, response_count__gte=F('max_responses'), then=Value('full')),
            default=Value('active'),
            output_field=CharField(),
        ))
    )
    if search_query:
        surveys = surveys.filter(Q(title__icontains=search_query) | Q(description__icontains=search_query))
    if status_filter != 'all':
        surveys = surveys.filter(management_status=status_filter)
    paginator = Paginator(surveys.order_by(*sort_fields[sort_order]), 12)
    page_obj = paginator.get_page(request.GET.get('page'))
    for survey in page_obj.object_list:
        survey.access = SurveyAccess(role=(
            SurveyCollaborator.ROLE_OWNER if survey.creator_id == request.user.pk
            else survey.collaborator_role
        ))
        survey.status_label, survey.status_badge = status_labels[survey.management_status]

    context = {
        'surveys': page_obj.object_list,
        'page_obj': page_obj,
        'paginator': paginator,
        'is_paginated': paginator.num_pages > 1,
        'result_count': paginator.count,
        'search_query': search_query,
        'status_filter': status_filter,
        'sort_order': sort_order,
        'pagination_query': urlencode({'q': search_query, 'status': status_filter, 'sort': sort_order}),
    }
    return render(request, 'surveys/survey_management/survey_list.html', context)


@login_required
def survey_create(request):
    if request.method == 'POST':
        form = SurveyForm(request.POST, request.FILES)
        if form.is_valid():
            survey = form.save(commit=False)
            survey.creator = request.user
            survey.is_quiz = False
            raw_password = form.cleaned_data.get('password')
            if raw_password:
                survey.password = make_password(raw_password)
            survey.is_active = False
            survey.save()
            SurveyCollaborator.objects.get_or_create(
                survey=survey,
                user=request.user,
                defaults={"role": SurveyCollaborator.ROLE_OWNER},
            )
            messages.success(request, 'Đã tạo khảo sát ở trạng thái nháp. Hãy xuất bản khi sẵn sàng!')
            return redirect('surveys:survey_detail_token', token=make_survey_token(survey.pk))
    else:
        form = SurveyForm(initial={'is_active': False})

    return render(request, 'surveys/survey_management/survey_form.html', {
        'form': form,
        'title': 'Tạo khảo sát mới'
    })


@login_required
def survey_edit(request, pk):
    survey = get_object_or_404(Survey, pk=pk, is_deleted=False)
    access = get_survey_access(request.user, survey)
    if not access.can_edit:
        messages.error(request, 'Bạn không có quyền chỉnh sửa khảo sát này!')
        return redirect('surveys:survey_detail', pk=survey.pk)

    if request.method == 'POST':
        existing_password = survey.password
        form = SurveyForm(request.POST, request.FILES, instance=survey)
        if form.is_valid():
            survey = form.save(commit=False)
            survey.is_quiz = False
            raw_password = form.cleaned_data.get('password')
            if form.cleaned_data.get('remove_password'):
                survey.password = ''
            else:
                survey.password = make_password(raw_password) if raw_password else existing_password
            survey.save()
            messages.success(request, 'Đã cập nhật khảo sát thành công!')
            return redirect('surveys:survey_detail_token', token=make_survey_token(survey.pk))
    else:
        form = SurveyForm(instance=survey)

    return render(request, 'surveys/survey_management/survey_form.html', {
        'form': form,
        'survey': survey,
        'title': 'Chỉnh sửa khảo sát'
    })


def survey_detail_token(request, token):
    """Chi tiết khảo sát (URL mã hóa token)"""
    try:
        pk = parse_survey_token(token)
    except Exception:
        return redirect('surveys:home')
    return _survey_detail_core(request, pk)


def survey_detail(request, pk):
    """Chi tiết khảo sát (URL cũ: /survey/<id>/) -> redirect sang URL token để không lộ ID"""
    return redirect('surveys:survey_detail_token', token=make_survey_token(pk))


def _survey_detail_core(request, pk):
    survey = get_object_or_404(Survey, pk=pk, is_deleted=False)
    access = get_survey_access(request.user, survey)
    can_edit = access.can_edit
    can_view_results = access.can_view_results
    questions = (
        survey.questions.order_by('order', 'pk')
        if can_view_results else survey.questions.none()
    )

    now = timezone.now()
    is_expired = bool(survey.expires_at and survey.expires_at < now)
    responses_count = survey.responses.count()
    max_responses = survey.max_responses
    is_limit_reached = bool(max_responses) and responses_count >= max_responses
    remaining_slots = max(0, max_responses - responses_count) if max_responses else None

    if not survey.is_active:
        survey_status = 'draft'
    elif survey.starts_at and survey.starts_at > now:
        survey_status = 'scheduled'
    elif is_expired:
        survey_status = 'expired'
    elif is_limit_reached:
        survey_status = 'full'
    else:
        survey_status = 'active'
    status_labels = {
        'draft': ('Nháp / Đã tắt', 'secondary'),
        'scheduled': ('Chưa đến giờ mở', 'info'),
        'expired': ('Đã hết hạn', 'secondary'),
        'full': ('Đủ phản hồi', 'warning'),
        'active': ('Đang nhận phản hồi', 'success'),
    }
    survey_status_label, survey_status_badge = status_labels[survey_status]
    template_name = 'surveys/survey_management/survey_builder.html' if can_edit else 'surveys/survey_management/survey_detail.html'

    context = {
        'survey': survey,
        'questions': questions,
        'survey_status': survey_status,
        'survey_status_label': survey_status_label,
        'survey_status_badge': survey_status_badge,
        'can_take': survey_status == 'active',
        'responses_count': responses_count,
        'is_expired': is_expired,
        'is_limit_reached': is_limit_reached,
        'remaining_slots': remaining_slots,
        'can_edit': can_edit,
        'can_view_results': can_view_results,
        'user_role': access.role,
        'builder_mode': can_edit,
        'share_link': request.build_absolute_uri(
            reverse('surveys:survey_take_token', args=[make_survey_token(survey.pk)])
        ),
        'share_link_view': request.build_absolute_uri(
            reverse('surveys:survey_take_token', args=[make_survey_token(survey.pk)])
        ),
    }

    if can_edit:
        context['settings_form'] = SurveyForm(instance=survey)
        context['share_link_edit'] = request.build_absolute_uri(
            reverse('surveys:survey_edit_token', args=[make_survey_token(survey.pk)])
        )
        responses = survey.responses.all()
        total_responses_count = responses.count()

        stats = []
        for question in questions:
            question_id_str = str(question.id)

            if question.question_type not in ['text', 'single', 'multiple', 'upload']:
                continue

            if question.question_type == 'text':
                text_answers = []
                for response in responses:
                    if response.response_data and question_id_str in response.response_data:
                        answer_value = response.response_data[question_id_str]
                        if isinstance(answer_value, str) and answer_value.strip():
                            text_answers.append(answer_value)

                stats.append({
                    'question': question,
                    'type': 'text',
                    'answers': text_answers[:10],
                    'total': len(text_answers)
                })
            elif question.question_type == 'upload':
                q_attachments = (
                    ResponseAttachment.objects
                    .filter(response__survey=survey, question=question)
                    .order_by("-uploaded_at")
                )
                stats.append({
                    'question': question,
                    'type': 'upload',
                    'attachments': list(q_attachments[:10]),
                    'total': q_attachments.count(),
                })
            else:
                choice_stats = []
                if question.options:
                    for idx, option_text in enumerate(question.options):
                        count = 0
                        for response in responses:
                            if response.response_data and question_id_str in response.response_data:
                                answer_value = response.response_data[question_id_str]
                                if question.question_type == 'single':
                                    if answer_value == option_text:
                                        count += 1
                                elif question.question_type == 'multiple':
                                    if isinstance(answer_value, list) and option_text in answer_value:
                                        count += 1

                        percentage = (count / total_responses_count * 100) if total_responses_count > 0 else 0
                        choice_stats.append({
                            'option': option_text,
                            'index': idx,
                            'count': count,
                            'percentage': round(percentage, 1)
                        })

                stats.append({
                    'question': question,
                    'type': question.question_type,
                    'choices': choice_stats,
                    'total': total_responses_count
                })

        context['stats'] = stats
        context['total_responses'] = total_responses_count
        context['responses'] = responses

    return render(request, template_name, context)


@login_required
def survey_delete(request, pk):
    survey = get_object_or_404(Survey, pk=pk, is_deleted=False)
    access = get_survey_access(request.user, survey)
    if not access.can_delete:
        messages.error(request, 'Bạn không có quyền xóa khảo sát này!')
        return redirect('surveys:survey_detail', pk=survey.pk)

    if request.method == 'POST':
        survey.is_deleted = True
        survey.is_active = False
        survey.deleted_at = timezone.now()
        survey.save(update_fields=['is_deleted', 'is_active', 'deleted_at'])
        messages.success(request, 'Đã xóa khảo sát. Khảo sát sẽ ngừng nhận phản hồi.')
        return redirect('surveys:survey_list')

    return render(request, 'surveys/survey_management/survey_confirm_delete.html', {
        'survey': survey
    })


