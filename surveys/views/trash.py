from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Count, Q
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_POST

from ..models import Survey, SurveyCollaborator
from ..permissions import get_survey_access


@login_required
@require_GET
def survey_trash(request):
    query = " ".join(request.GET.get("q", "").split())
    surveys = (
        Survey.objects.filter(is_deleted=True)
        .filter(
            Q(creator=request.user)
            | Q(
                collaborators__user=request.user,
                collaborators__role=SurveyCollaborator.ROLE_OWNER,
            )
        )
        .annotate(
            question_count=Count("questions", distinct=True),
            response_count=Count("responses", distinct=True),
        )
        .distinct()
        .order_by("-deleted_at", "-pk")
    )
    if query:
        surveys = surveys.filter(Q(title__icontains=query) | Q(description__icontains=query))

    paginator = Paginator(surveys, 12)
    page_obj = paginator.get_page(request.GET.get("page"))
    return render(
        request,
        "surveys/survey_management/survey_trash.html",
        {
            "surveys": page_obj.object_list,
            "page_obj": page_obj,
            "paginator": paginator,
            "is_paginated": paginator.num_pages > 1,
            "q": query,
            "search_query": query,
            "pagination_query": urlencode({"q": query}) if query else "",
            "total_count": paginator.count,
            "result_count": paginator.count,
        },
    )


@login_required
@require_POST
def survey_restore(request, pk):
    survey = get_object_or_404(Survey, pk=pk, is_deleted=True)
    if not get_survey_access(request.user, survey).can_delete:
        return HttpResponseForbidden("Bạn không có quyền khôi phục khảo sát này.")

    survey.is_deleted = False
    survey.deleted_at = None
    survey.is_active = False
    survey.save(update_fields=["is_deleted", "deleted_at", "is_active", "updated_at"])
    messages.success(request, "Đã khôi phục khảo sát ở trạng thái nháp. Hãy xuất bản khi sẵn sàng!")
    return redirect("surveys:survey_list")
