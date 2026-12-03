"""Exercise the respondent form without recording a response."""
from django.contrib.auth.decorators import login_required
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from ..forms import ResponseForm
from ..models import Survey
from ..permissions import get_survey_access
from .take import _render_take_form


@login_required
@require_http_methods(['GET', 'POST'])
@never_cache
def survey_preview(request, pk):
    survey = get_object_or_404(Survey, pk=pk, is_deleted=False)
    if not get_survey_access(request.user, survey).can_edit:
        return HttpResponseForbidden('Bạn không có quyền xem trước khảo sát này.')

    questions = list(survey.questions.order_by('order', 'pk'))
    form = ResponseForm(
        request.POST if request.method == 'POST' else None,
        request.FILES if request.method == 'POST' else None,
        survey=survey,
        questions=questions,
    )
    # Deliberately stop at validation. Preview must never call the response,
    # attachment, captcha, email or participation-session saving paths.
    preview_success = request.method == 'POST' and form.is_valid()
    return _render_take_form(
        request, survey, questions, form,
        reverse('surveys:survey_detail', args=[survey.pk]),
        preview_mode=True, preview_success=preview_success,
    )
