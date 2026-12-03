from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Case, IntegerField, Q, Value, When
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from ..collaborator_forms import CollaboratorAddForm, CollaboratorRoleForm
from ..models import Survey, SurveyCollaborator
from ..permissions import get_survey_access


def _collaborator_by_id(survey, raw_id):
    value = (raw_id or '').strip()
    if not value.isascii() or not value.isdecimal() or len(value) > 19:
        raise Http404
    membership_id = int(value)
    if not 0 < membership_id <= 9223372036854775807:
        raise Http404
    return get_object_or_404(
        SurveyCollaborator.objects.select_related('user'), pk=membership_id, survey=survey,
    )


def _collaborator_listing(survey, params):
    search_query = params.get('q', '').strip()[:200]
    role_filter = params.get('role', 'all')
    if role_filter not in {'all', SurveyCollaborator.ROLE_OWNER,
                           SurveyCollaborator.ROLE_EDITOR, SurveyCollaborator.ROLE_VIEWER}:
        role_filter = 'all'
    # Creator access is inherent; show it separately even without a membership.
    memberships = survey.collaborators.exclude(user_id=survey.creator_id)
    total = memberships.count()
    if search_query:
        memberships = memberships.filter(
            Q(user__username__icontains=search_query) | Q(user__email__icontains=search_query)
        )
    if role_filter != 'all':
        memberships = memberships.filter(role=role_filter)
    memberships = memberships.select_related('user').annotate(role_order=Case(
        When(role=SurveyCollaborator.ROLE_OWNER, then=Value(0)),
        When(role=SurveyCollaborator.ROLE_EDITOR, then=Value(1)),
        default=Value(2), output_field=IntegerField(),
    )).order_by('role_order', 'user__username', 'pk')
    paginator = Paginator(memberships, 12)
    page_obj = paginator.get_page(params.get('page'))
    query = {'q': search_query, 'role': role_filter}
    redirect_query = {}
    if search_query:
        redirect_query['q'] = search_query
    if role_filter != 'all':
        redirect_query['role'] = role_filter
    if params.get('page'):
        redirect_query['page'] = page_obj.number
    return {
        'collaborators': page_obj.object_list,
        'total_collaborators': total,
        'result_count': paginator.count,
        'search_query': search_query,
        'role_filter': role_filter,
        'page_obj': page_obj,
        'paginator': paginator,
        'is_paginated': paginator.num_pages > 1,
        'pagination_query': urlencode(query),
    }, redirect_query


@require_http_methods(['GET', 'POST'])
@login_required
def survey_collaborators(request, pk):
    survey = get_object_or_404(Survey.objects.select_related('creator'), pk=pk, is_deleted=False)
    if not get_survey_access(request.user, survey).can_manage_collaborators:
        messages.error(request, 'Bạn không có quyền quản lý cộng tác viên của khảo sát này.')
        return redirect('surveys:survey_detail', pk=survey.pk)

    context, redirect_query = _collaborator_listing(survey, request.GET)
    add_form = CollaboratorAddForm(survey=survey)
    action_error = None
    status = 200

    def after_success():
        if not get_survey_access(request.user, survey).can_manage_collaborators:
            return redirect('surveys:survey_detail', pk=survey.pk)
        url = reverse('surveys:survey_collaborators', args=[survey.pk])
        if redirect_query:
            url += '?' + urlencode(redirect_query)
        return redirect(url)

    if request.method == 'POST':
        action = request.POST.get('action', '').strip()
        if action == 'add':
            data = request.POST.copy()
            if not data.get('role', '').strip():
                data['role'] = SurveyCollaborator.ROLE_VIEWER
            add_form = CollaboratorAddForm(data, survey=survey)
            if add_form.is_valid():
                _, created = SurveyCollaborator.objects.get_or_create(
                    survey=survey, user=add_form.cleaned_data['user'],
                    defaults={'role': add_form.cleaned_data['role']},
                )
                if created:
                    messages.success(request, 'Đã thêm cộng tác viên.')
                    return after_success()
                # A concurrent Add must never overwrite an existing role.
                add_form.add_error('user', 'Tài khoản này đã là cộng tác viên. Hãy dùng Cập nhật để đổi vai trò.')
        elif action in {'update', 'remove'}:
            collaborator = _collaborator_by_id(survey, request.POST.get('collab_id'))
            if collaborator.user_id == survey.creator_id:
                action_error = 'Không thể thay đổi quyền hoặc xóa người tạo khảo sát.'
            elif action == 'remove':
                # The immutable creator remains Owner even when all memberships are removed.
                collaborator.delete()
                messages.success(request, 'Đã xóa cộng tác viên.')
                return after_success()
            else:
                role_form = CollaboratorRoleForm(request.POST)
                if not role_form.is_valid():
                    action_error = 'Vui lòng chọn vai trò hợp lệ để cập nhật cộng tác viên.'
                elif not collaborator.user.is_active:
                    action_error = 'Không thể cập nhật quyền cho tài khoản chưa hoạt động. Bạn vẫn có thể xóa cộng tác viên này.'
                else:
                    role = role_form.cleaned_data['role']
                    if collaborator.role != role:
                        collaborator.role = role
                        collaborator.save(update_fields=['role'])
                        messages.success(request, 'Đã cập nhật vai trò.')
                    else:
                        messages.info(request, 'Vai trò không thay đổi.')
                    return after_success()
        else:
            action_error = 'Thao tác không hợp lệ. Vui lòng thử lại bằng biểu mẫu trên trang.'
        status = 400

    context.update({
        'survey': survey,
        'add_form': add_form,
        'action_error': action_error,
        'ROLE_OWNER': SurveyCollaborator.ROLE_OWNER,
        'ROLE_EDITOR': SurveyCollaborator.ROLE_EDITOR,
        'ROLE_VIEWER': SurveyCollaborator.ROLE_VIEWER,
    })
    return render(request, 'surveys/survey_management/survey_collaborators.html', context, status=status)
